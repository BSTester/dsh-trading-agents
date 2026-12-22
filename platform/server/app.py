"""FastAPI 应用（WP6 补遗 C）：HTTP 面 + 唯一分发函数 handle。

移植源（逐行为准）：
  * ``plugins/workbench/src/rpc.js:97-243`` —— handle(endpoint, payload)：载荷对象性、
    ``_refresh`` 剥离、逐端点字段白名单、snapshot 合并点（rpc.js:104-107）、switch-mode、
    ``confirmation``（空载荷直读，不进缓存；rpc.js:114-119）、``confirm-decide``（唯一人工
    批准通道，字段仅 id/decision；rpc.js:120-126）、audit 的 trades 兜底（rpc.js:145-158）、
    plan/schedule/reconcile（rpc.js:185-195）、plan-execute 的动作映射与校验顺序
    （rpc.js:196-223）、series（rpc.js:224-237）、未知端点与 WorkbenchError →
    ``trading/invalid-operation`` 信封（rpc.js:238-242）；
  * Node 原实现（已退役，见 git 历史 ``aaa5f42^``）—— 路由顺序、白名单 404 先于 handle、
    content-type 415、1MB 413、坏 JSON 400、静态托管与 SPA 兜底、500 兜底信封；
  * Node 服务层原实现（已退役，见 git 历史 ``aaa5f42^``）—— sendJson / authorized / unauthorized 的等价物；
  * ``plugins/workbench/src/analytics.js`` —— 逐端点参数构造（在 ``server.compute``）。

与 Node 侧的有意差异（均为「规格更严」而非语义变更）：
  1. ``auth`` 在中间件里统一判定（Node 服务层原实现逐分支散判），但判定条件与豁免面
     完全一致：token 非空时 ``/api/*`` 与 ``/mcp``（含 ``/mcp/...`` 任何子路径）需
     ``Authorization: Bearer <token>``。``/mcp`` 用「等值或前缀」判定而不是等值：SDK 将来若在
     ``/mcp`` 下加子路径，前缀判定保证新路径仍在鉴权分支内，不出现未鉴权旁路。
  2. ``/mcp`` 是真实 MCP streamable-http 端点（补遗任务 D）。SDK 的 ``streamable_http_app()``
     自带 ``lifespan=lambda app: session_manager.run()``，因此并入主 app 的 lifespan；路由用
     「插进主 router」而不是 ``app.mount()``（见 ``create_app`` 里的有意差异 10）。
  3. 端点白名单与静态路径在**路由层**判（先于 handle），使「白名单 404 不触达 handle」这一
     不变式由框架保证而不是约定；handle 内部对未知端点仍抛同样的 WorkbenchError。
  4. 阻塞取数（子进程/文件）经 ``asyncio.to_thread`` 让出事件循环——响应内容不变，
     只是不再阻塞其他请求。
  5. 405 的 ``detail`` 用 Node 原实现的错误码 ``trading/method-not-allowed``。
  6. 静态路径拼接用 ``lstrip('/')``（见 ``_serve_static_sync`` 的说明）。
  7. 非 POST/非 GET 的兜底路由显式把**所有**方法收进信封（Node 原实现已退役）：
     ``/api/wb/*`` 下非 POST → 405「仅 POST」，多段/含斜杠路径 → 404 unknown-endpoint，
     其余路径非 GET → 405「仅 GET」。否则会落到 Starlette 的 ``{"detail": "Method Not
     Allowed"}``，前端 ``response.json()`` 就拿不到统一信封。
  8. 体上限（413）只在 ``/api/wb/*`` 分支内判、且在白名单与 content-type 之后
     （沿用 Node 原实现已退役的顺序），不再对静态与白名单外请求生效；读取时按块计数
     （``request.stream()``），超限立刻 413，不先整读。
  9. 静态响应用显式 ``Content-Type`` 头而不是 ``media_type=``：Starlette 会给 ``text/*``
     追加 ``; charset=utf-8``，而已退役 Node 原实现的表里只有 ``.html`` 带 charset。
  10. WP7 任务 1：服务内调度器（``server/scheduler.py``，吸收 daemon 常驻循环）。装配走
      ``create_app(scheduler=...)``——None 才建真调度器（测试注入替身即可禁用）；启停并入
      lifespan，``/healthz`` 附带 ``scheduler: {alive, last_error}``。
"""
import asyncio
import contextlib
import importlib
import inspect
import json
from datetime import datetime, timezone
import os
import re
from pathlib import Path
from urllib.parse import unquote

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from mcp.server.mcpserver import MCPServer

from server import (audit_chain, caches, compute, futu_data, futu_push, mcp_discovery,
                    mcp_tools, oauth_flow, paper_trading, settings_api, store_access, trading,
                    v3_db, v3_mcp, v3_ratelimit)
from server.config import load_config
from server.store_access import WorkbenchError

Body = dict  # 文档用途：handle 的载荷一律是普通 dict

# 已退役 Node 原实现的 MIME 表：**只认这张手写表**，未收录扩展名回落 octet-stream。
# 刻意不用 ``mimetypes.guess_type``：它会读 /etc/mime.types 等主机文件，同一份代码在不同
# 机器上给出不同 Content-Type（且会给 text/* 追加 charset），与已退役 Node 原实现不可比。
MIME = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript",
    ".css": "text/css",
    ".json": "application/json",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".woff2": "font/woff2",
    ".map": "application/json",
}

MAX_PAYLOAD = 1024 * 1024  # 与 Node 原实现（已退役）collectBody 默认上限一致
#: 静态根：V3 工作台（Ant Design Pro 版，platform/web-pro）构建产物，挂在**根路径**。
#: 构建：cd platform/web-pro && npm run build（产物 dist/，由本服务在 / 下直接服务）。
DEFAULT_DIST = Path(__file__).resolve().parent.parent / "web-pro" / "dist"

# 兜底路由的方法面：Node 原实现（已退役）对每个路径段都只按「是不是 POST/GET」分派，
# 其余方法一律落统一信封，因此这里收全 HTTP 方法，绝不再落到 Starlette 的默认 405。
ALL_METHODS = ("GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD")
NON_GET_METHODS = ("POST", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD")

# 分析类端点（rpc.js:114-171）：白名单字段 + 缓存错误码 trading/analytics-unavailable
ANALYTICS_ENDPOINTS = {
    "equity": ("mode", "window"),
    "positions": ("mode", "window"),
    "correlation": ("tickers", "window"),
    "sensitivity": ("ticker", "strategy", "metric", "fast_grid", "slow_grid",
                    "buy_grid", "sell_grid", "start"),
    "risk": (),
    "trades": ("mode", "limit"),
    "events": ("ticker", "days"),
    "factors": ("tickers", "window", "as_of"),
    "ic": ("tickers", "factor", "forward", "window"),
    "sources": ("no_probe",),
    "instrument": ("ticker",),
    "quality": ("ticker",),
}

# 空载荷端点（rpc.js:104/115/146/188）；WP10 任务 1 起含流程页 pipeline（只读聚合）
EMPTY_PAYLOAD_ENDPOINTS = ("snapshot", "audit", "confirmation", "plan", "schedule", "reconcile",
                           "pipeline")

# rpc.js:121-123 的 confirm-decide 字段白名单：载荷只有编号与结论，**没有下单参数**——
# 确认通道不能变成下单通道。这也是唯一能批准实盘操作的入口（模型侧不进 MCP 工具面）。
CONFIRM_DECIDE_FIELDS = ("id", "decision")

# WP14 任务 4：rules-decide 的字段白名单——只有「哪条规则」与「批准还是停用」，
# **没有 spec/因子/权重字段**：审批通道不得变成改规则的通道（改规则只能重新提案走
# rules-validate）。与 confirm-decide 同构：动作端点、不进缓存、不进 MCP 工具面。
RULES_DECIDE_FIELDS = ("rule_id", "decision")

# rules 只读端点的字段白名单：只有可选的 status 过滤（取值域由 CLI/rule_engine 校验，
# 服务端不复制一份枚举——非法值经 core 桥的 ComputeError 带原因回到调用方）。
RULES_FIELDS = ("status",)

# WP15 任务 3：值班研究员队列三端点的字段白名单。三个动作**拆成三个端点**而不是一个
# ``{action: ...}`` 动作端点，是被两条硬约束逼出来的（原设计写的是一个 action 端点）：
#   ① ``list`` 必须 HTTP-only（只看队列，不是执行体的动作），而一个端点要么整体进工具面、
#      要么整体排除——HTTP 与 MCP 共用同一批处理函数，无法「半个端点」排除；
#   ② 工具面锁定不变式是「端点工具集 ≡ 端点清单 − 排除集」，拆开后 claim/report 各自
#      对应一个端点，``research-tasks-list`` 单独进排除集，账目仍然平（工具 77 / 端点 82）。
# claim 一个字段都不给：领取 = 取队首，任何参数只可能被用来越权指定任务（与
# confirm-decide 只有「编号+结论」同一思路）。report 只有结果三件套。
RESEARCH_TASKS_CLAIM_FIELDS = ()
RESEARCH_TASKS_REPORT_FIELDS = ("task_id", "ok", "result_ref", "err")
# list 是只读面板：状态过滤 + 单页上限（两者都在 compute.research_tasks_list 校验）。
RESEARCH_TASKS_LIST_FIELDS = ("status", "limit")

# rpc.js:69-70 的动作 → 指令类型映射（规格 §8.2 的 5 种里服务面可达的 4 种）
EXECUTE_ACTIONS = {
    "execute": "execute_plan",
    "cancel": "cancel_plan",
    "kill": "kill",
    "unkill": "unkill",
}

SWITCH_MODE_FIELDS = ("mode", "expected_mode", "confirmation")
PLAN_EXECUTE_FIELDS = ("plan_hash", "expected_mode", "confirmation", "action")
SERIES_FIELDS = ("ticker", "period", "limit")
# WP7：因子快照历史的载荷只有 limit（1..120 校验在 compute.factors_history）
FACTORS_HISTORY_FIELDS = ("limit",)
# WP11 任务 3：情绪快照历史/摘要的载荷只有 symbol 与 limit（limit 1..120 校验在
# compute.sentiment_history）；symbol 缺省返回最近一日采集摘要。
SENTIMENT_HISTORY_FIELDS = ("symbol", "limit")
# WP7 任务 3：受约束交易工具的载荷白名单（逐工具定义；与 mcp_tools 的 params 同形）。
# 交易工具的载荷刻意**不含 mode**（模式只认模式文件，杜绝声明模式旁路）也不含口令
# （live 授权=Web 业务确认卡片，不是对话口令）；client_order_id 是幂等编号（可省）。
# WP8 任务 6 扩面：place 增加 order_type/time_in_force/session/aux_price/lot_type/remark/
# order_class/multi_leg_info（官方 place-order 全字段；price 改为按 order_type 条件必填，
# 条件必填/枚举/互斥校验在闸门字段校验层——本层只拒白名单外字段）；modify 增加 aux_price。
TRADE_PLACE_FIELDS = ("symbol", "side", "qty", "order_type", "price", "time_in_force",
                      "session", "aux_price", "lot_type", "remark", "order_class",
                      "multi_leg_info", "client_order_id")
TRADE_MODIFY_FIELDS = ("order_id", "symbol", "side", "qty", "price", "aux_price",
                       "client_order_id")
TRADE_CANCEL_FIELDS = ("order_id", "symbol", "client_order_id")
# 账户查询只受模式约束直通 broker；mode 缺省读模式文件（实时查询，不进缓存）
ACCOUNT_QUERY_FIELDS = ("mode",)
# WP8 任务 6：推送订阅管理面的载荷白名单。push_status 空载荷（只读状态，TTL 0）；
# push_subscribe/push_unsubscribe 只有 4 个订阅通道——**不是交易**：不改模式、不过风控、
# 不产生订单。通道内的项（字符串/list）与 kline 内键由 futu_push.normalize_items 校验
# （坏参数 → trading/invalid-operation），推送未启用 → trading/push-unavailable。
PUSH_STATUS_FIELDS = ()
PUSH_SUBSCRIBE_FIELDS = ("quote", "order_book", "ticker", "kline")
# WP8 任务 7：设置页（读写在 server/settings_api.py）。openapi_config 空载荷=读状态、
# 带载荷=保存（校验 → 写私钥 0600 → 写凭据 JSON → 联动 futu_channel，全部先校验后落盘）；
# openapi_test 无载荷（用已保存凭据发一次真实 trading-days GET 并计时）。响应**绝不**
# 含私钥 PEM 原文与完整 app_key（settings_api 保证，测试全文 grep 钉死）；两个端点
# 有意不在 MCP 工具面（mcp_tools.MCP_EXCLUDED_ENDPOINTS）。实时直通：不进 caches.cached。
OPENAPI_CONFIG_FIELDS = settings_api.CONFIG_FIELDS
OPENAPI_TEST_FIELDS = ()
# WP8：OAuth 2.1+PKCE 授权流程管理面（生命周期在 server/oauth_flow.py）。
# action 三值（start/status/cancel）；start 可带 client_id（缺省自动注册或复用
# 凭据文件已存的）。与 openapi_config 同类：进 token 认证与 snapshot 声明，
# 有意不进 MCP 工具面（mcp_tools.MCP_EXCLUDED_ENDPOINTS）——凭据管理是人工动作。
OPENAPI_OAUTH_FIELDS = ("action", "client_id")
# WP10 任务 2：自动流水线设置面（读写组装在 server/settings_api.py）。空载荷=读有效
# 配置、带载荷=校验（复用 trading_core.autopipeline.apply_overlay，与调度侧同一实现）
# 后原子写 trading-platform.json 的 auto_pipeline 键。与设置页三端点同类：进 token
# 认证与 snapshot 声明，**有意不进 MCP 工具面**——模型不得自拨自动执行开关（同
# 「模型不能自批实盘单」的边界；MCP_EXCLUDED_ENDPOINTS 是这条规则的唯一落点）。
AUTO_PIPELINE_FIELDS = settings_api.AUTO_PIPELINE_FIELDS
# WP8 任务 3：OpenAPI 交易只读端点的载荷白名单（逐端点定义；与 mcp_tools 的工具字段
# 逐键同形，锁定测试比对）。这些端点是**读类**：只受模式约束（mode 缺省读模式文件），
# 业务参数（code/market/exchange/page_flag/...）整体下传 trading.TradeGate._read；
# 时间戳是微秒整数、枚举（order_type/trd_market/exchange）在 mcp_tools 的 schema 层
# 与 OpenApiTrade 的方法层各拒一次（坏参数零网络往返）。实时直通，不进任何缓存。
OPENAPI_TRADE_FIELDS = {
    "trade_max_qty": ("code", "order_type", "price", "order_id", "mode"),
    "orders_open": ("market", "page_flag", "page_size", "mode"),
    "orders_history": ("market", "code", "start", "end", "page_flag", "page_size",
                       "mode"),
    "orders_detail": ("exchange", "order_ids", "mode"),
    "deals_today": ("market", "page_flag", "page_size", "mode"),
    "deals_history": ("market", "code", "start", "end", "page_flag", "page_size",
                      "mode"),
}
# WP8 富途实时直通端点的载荷白名单（深校验在 server/futu_data.py：code 归一/必填/内键）。
# 实时类 TTL 0，不进 CACHE_TTL_MS/ENDPOINT_SHAPE；WP8 任务 2 的基本五类
# （info_basicinfo/info_trading_days/info_search/info_market_state/quote_history_kline_v2）
# 进 TTL 表并在 FutuData 内做 value 层缓存。响应由 futu_data.handle 直接给出。
FUTU_FIELDS = {
    "rt_quote": ("codes",),
    "rt_order_book": ("code",),
    "capital_flow": ("code",),
    "capital_flow_history": ("code", "days"),
    "capital_distribution": ("code",),
    "option_expiration": ("code",),
    "option_chain": ("code", "field_filter"),
    "option_screen": ("filter",),
    # WP8 任务 2：OpenAPI 行情接入的 9 个增量端点（与 mcp_tools 的工具字段同形）
    "market_snapshot": ("codes",),
    "cur_kline": ("code", "num", "ktype", "autype", "extended_time"),
    "rt_data": ("code", "request_section"),
    "rt_ticker": ("code", "num", "period"),
    "info_basicinfo": ("codes",),
    "info_trading_days": ("market", "start", "end"),
    "info_search": ("keyword", "size", "news_type", "sort_type", "lang"),
    "info_market_state": ("codes", "is_contain_ba", "is_contain_overnight"),
    "quote_history_kline_v2": ("code", "start", "end", "ktype", "autype",
                               "num", "extended_time"),
    # WP12 任务 4：数据面端点载荷白名单（深校验在 server/futu_data.py：必填/类型/
    # 形状；取值范围与枚举由传输层方法组按锁定表常量判）。三个 HTTP-only 端点
    # （warrant_screen/modify_user_security/info_rehab）同样在这里过白名单——
    # 「不进 MCP 工具面」不影响它们在服务端点面的载荷约束。
    "economic_calendar_hot": ("limit", "next_key", "date", "timezone"),
    "economic_calendar_search": ("keyword", "search_type", "limit", "next_key",
                                 "time_order_type"),
    "info_owner_plate": ("code",),
    "info_rehab": ("code", "divi_mode"),
    "plate_list": ("market", "plate_class"),
    "plate_stock": ("plate_code", "sort_field", "ascend", "price_type",
                    "leverage_direction", "leverage_multiple", "next_key", "limit"),
    "stock_screen": ("screen_queries", "retrieve_queries", "sort", "sorts", "next_key",
                     "limit", "watchlist_stock_ids", "holding_stock_ids",
                     "user_stock_list_mode"),
    "warrant_screen": ("market_type", "is_delay", "only_count", "stock_owner",
                       "screen_groups", "sorts", "next_key", "limit"),
    "ipo_list": ("market", "request_type"),
    "short_daily_volume": ("code", "count"),
    "short_interest": ("code", "count"),
    "watchlist_list": ("group_name",),
    "watchlist_groups": ("group_type",),
    "modify_user_security": ("op", "code_list", "group_name"),
    "f10_detail": ("code", "section", "params"),
    "derivative_detail": ("code", "section", "params"),
}


def error_envelope(code, message, status):
    """``sendJson(res, status, {ok:false, error:{code, message, details:{}}})``。"""
    return JSONResponse(status_code=status,
                        content={"ok": False, "error": {"code": code, "message": message,
                                                        "details": {}}})


def _is_refresh(payload):
    """rpc.js:125 的 ``forceRefresh === true``：只有严格 true 才算强制刷新。

    有意差异 5：Python 里 ``True == 1``，若不显式判类型，``{"_refresh": 1}`` 会被误当成
    强制刷新；``is True`` 与 JS 的 ``===`` 对齐。
    """
    return payload.get("_refresh") is True


def _takes_no_payload(endpoint, payload):
    """rpc.js 各空载荷分支（snapshot/audit/confirmation/plan/schedule/reconcile）的等价约束。

    snapshot 例外：payload 非空走未知端点分支（rpc.js:104 只在空载荷时命中快照合并点）。
    """
    if endpoint == "snapshot":
        return
    if payload:
        raise WorkbenchError(f"{endpoint} takes no payload")


def _check_fields(endpoint, payload, allowed):
    """rpc.js:109-111/116-118/156-158/186-188 的白名单校验。"""
    if any(key not in allowed for key in payload):
        raise WorkbenchError(f"Unexpected {endpoint} field")


def create_handler(home, analytics=None, series=None, core=None, command_home=None,
                   trade=None, futu=None, push=None):
    """``rpc.js:64-231 createRpcHandler`` 的 Python 等价物；返回 ``handle(endpoint, payload)``。

    - ``analytics``：``{endpoint: callable(payload, force) -> value}``（缺省走 compute 子进程，
      即 ``compute.DEFAULT_ANALYTICS``——分析层默认表只有这一份，app 不再另立一份；Node 侧
      对应 ``createRpcHandler(store, deps).deps.analytics``）；
    - ``series``：``callable(ticker, period, limit) -> value``（缺省 compute.series）；
    - ``core``：``{name: callable() -> value}``，name ∈ snapshot-plan/schedule/reconcile；
    - ``command_home``：指令落盘根，缺省 ``home``（服务侧 DSH_HOME）；
    - ``trade``（WP7 任务 3）：``TradeGate``（缺省按 home 构造默认闸门，broker 经
      ``trading_core.broker`` + ``trading_datasource``；测试注入替身即可离线）；
    - ``futu``（WP8）：富途实时直通提供方（缺省 ``futu_data.FutuData(home=home)``——
      MCP 通道经 ``trading_datasource.futu_mcp.call_tool``；WP8 任务 2 起
      ``futu_channel=openapi`` 时切 OpenAPI REST 后端，通道路由在 futu_data；
      测试注入替身即可离线）。
    - ``push``（WP8 任务 6）：富途 WS 推送运行时（``futu_push.PushRuntime``；
      ``create_app`` 把同一个实例同时给 lifespan 与 handler）。缺省 None = 未接线：
      ``push_status`` 如实报 disabled，``push_subscribe``/``push_unsubscribe`` 返回
      ``trading/push-unavailable``——绝不假装订阅成功。
    """
    if home is None:
        home = os.environ.get("DSH_HOME") or str(Path.home() / ".dsh")
    if analytics is None:
        analytics = dict(compute.DEFAULT_ANALYTICS)
        # 本地 SQLite 模拟盘是唯一账户事实源：equity / positions / trades 直接读取本地账本，
        # 不再请求富途模拟/实盘下单账户或旧版 quant-ledger.json。
        analytics["equity"] = lambda payload, force, _h=home: paper_trading.get_engine(_h).equity_curve_view(
            window=int((payload or {}).get("window") or 250)
        )
        analytics["positions"] = lambda payload, force, _h=home: paper_trading.get_engine(_h).positions_groups_view()
        def _paper_trades_view(payload, force, _h=home):
            rows = paper_trading.get_engine(_h).list_fills(limit=int((payload or {}).get("limit") or 100))
            enriched = []
            for r in rows:
                side_u = str(r.get("side") or "").upper()
                item = dict(r)
                item.setdefault("date", r.get("created_at"))
                item.setdefault("ticker", r.get("symbol"))
                item.setdefault("action", side_u)
                item.setdefault("action_label", "买入" if side_u == "BUY" else "卖出")
                item.setdefault("shares", r.get("qty"))
                item.setdefault("price", r.get("price_local"))
                item.setdefault("fee", r.get("fee_base"))
                item.setdefault("reason", r.get("source_kind") or "manual")
                enriched.append(item)
            return {
                "mode": "sim",
                "source": "local/paper_trading.db",
                "trades": enriched,
            }

        analytics["trades"] = _paper_trades_view
    else:
        analytics = dict(analytics)
    if series is None:
        series = compute.series
    if core is None:
        core = {name: (lambda name=name: compute.snapshot_cli(name))
                for name in compute.SNAPSHOT_COMMANDS}
        # WP7：因子快照历史走同一 core 桥（limit 由路由透传，compute 侧校验）
        core["factors-history"] = lambda limit=30: compute.factors_history(limit)
        # WP11 任务 3：情绪快照历史/摘要同走 core 桥（symbol/limit 透传，compute 侧校验）
        core["sentiment-history"] = lambda symbol=None, limit=30: compute.sentiment_history(
            symbol, limit)
        # WP14 任务 4：规则候选池读/批准同走 core 桥（读取与状态流转的**唯一实现**在
        # trading_core：rule_engine 状态机 + rules 表；服务进程不直连该表）。
        # ``rules-decide`` 是**进程内动作端点**（compute 直接调 ``rule_engine.decide_rule``），
        # **没有 CLI 等价物**：批准来源由 compute 固定为 "web"，不经载荷、不经参数——
        # 离线可复现的批准入口就是模型自批入口（规格 §9.4/§9.5）。
        core["rules"] = lambda status=None: compute.rules_list(status)
        core["rules-decide"] = lambda rule_id, decision: compute.rules_decide(
            rule_id, decision, home=home)
        # WP15 任务 3：值班研究员队列（L3）——领取/回报是**服务进程内动作**（compute 直连
        # trading_core：research_queue 业务层 + store 状态机）。进程内的理由与规则审批同源：
        # 队列是本地 SQLite，而回收/失败告警必须与状态迁移同进程写入 alerts 表；这两个动作
        # 也不是人拍板的动作，没有「离线等价入口 = 自批通道」的顾虑。
        core["research-tasks-claim"] = lambda: compute.research_tasks_claim(home=home)
        core["research-tasks-report"] = lambda task_id, ok, result_ref=None, err=None: (
            compute.research_tasks_report(task_id, ok, result_ref, err, home=home))
        core["research-tasks-list"] = lambda status=None, limit=50: (
            compute.research_tasks_list(status, limit, home=home))
    if trade is None:
        trade = trading.TradeGate(home)
    if futu is None:
        futu = futu_data.FutuData(home=home)
    write_home = home if command_home is None else command_home

    def handle(endpoint, raw_payload):
        try:
            # rpc.js:99-101：载荷必须是对象（非 dict / 数组一律拒绝）
            if not isinstance(raw_payload, dict):
                raise WorkbenchError("Expected an object payload")
            # rpc.js:103：`_refresh` 是绕过缓存的旁路标记，不参与字段校验
            payload = {key: value for key, value in raw_payload.items() if key != "_refresh"}
            force = _is_refresh(raw_payload)

            if endpoint == "snapshot" and not payload:
                # rpc.js:104-107：向客户端声明本 Host 实际提供哪些接口（合并点）
                # WP24：`watchlist`＝平台关注池（唯一实现 trading_core.watchlist，读法见
                # compute.watchlist_symbols），供前端标的输入框的联想候选；持仓候选另由
                # `positions` 端点提供。放在这份**全局轮询**的载荷里而不是新增端点：
                # 端点数 82 与 MCP 工具数 77 是锁定不变式（tests/test_wp6_store_access.py、
                # tests/test_wp8_tool_locks.py），且前端已经在轮询 snapshot。
                return {"ok": True, "value": {**store_access.snapshot(home),
                                              "endpoints": store_access.endpoints(),
                                              "watchlist": compute.watchlist_symbols(home)}}
            if endpoint == "switch-mode":
                _check_fields(endpoint, payload, SWITCH_MODE_FIELDS)
                return {"ok": True, "value": store_access.switch_mode(
                    home, mode=payload.get("mode"), expected_mode=payload.get("expected_mode"),
                    confirmation=payload.get("confirmation"))}
            if endpoint == "confirmation":
                # rpc.js:114-119：空载荷直读内存态，**不进缓存**——缓存住「待确认」会让
                # 界面拿到一个已经处理掉的请求。跨进程边界见 store_access 文件头：
                # 这里只反映服务进程自身发起的确认，看不到 Harness（Node）进程的待确认。
                _takes_no_payload(endpoint, payload)
                return {"ok": True, "value": {"pending": store_access.confirmation_view(home),
                                              "ttl_ms": store_access.CONFIRM_TTL_MS}}
            if endpoint == "confirm-decide":
                # rpc.js:120-126：唯一能批准实盘操作的通道；载荷只有编号与结论。
                _check_fields(endpoint, payload, CONFIRM_DECIDE_FIELDS)
                return {"ok": True, "value": store_access.decide_confirmation(
                    home, confirmation_id=payload.get("id"), decision=payload.get("decision"))}
            if endpoint == "rules":
                # WP14 任务 4：规则候选池只读列表（可选 status 过滤）。**不进缓存**：
                # 批准状态刚变过就必须立刻反映（与 auto_pipeline/openapi_config 同口径）。
                _check_fields(endpoint, payload, RULES_FIELDS)
                provider = core.get("rules")
                if provider is None:
                    raise WorkbenchError("Core bridge unavailable")
                try:
                    value = provider(payload.get("status"))
                except compute.ComputeError as error:
                    raise WorkbenchError(str(error)) from error
                return {"ok": True, "value": value}
            if endpoint == "rules-decide":
                # WP14 任务 4：规则上岗的唯一通道（passed → enabled 只在 rule_engine 放行）。
                # 载荷白名单挡死 spec 字段——审批不是改规则；也挡死 ``by``——批准来源由
                # compute 固定为 "web"，客户端无法自报来源。业务拒绝（未过门就启用/规则
                # 不存在）以 ``trading/invalid-operation`` 如实回，绝不当成功。
                # 实现是**进程内**调用（compute.rules_decide → rule_engine.decide_rule），
                # 不 spawn 子进程：``rules-decide`` CLI 子命令已删除，不存在离线等价入口。
                _check_fields(endpoint, payload, RULES_DECIDE_FIELDS)
                provider = core.get("rules-decide")
                if provider is None:
                    raise WorkbenchError("Core bridge unavailable")
                try:
                    value = provider(payload.get("rule_id"), payload.get("decision"))
                except compute.ComputeError as error:
                    return {"ok": False, "error": {"code": "trading/invalid-operation",
                                                   "message": str(error), "details": {}}}
                return {"ok": True, "value": value}
            if endpoint == "research-tasks-claim":
                # WP15 任务 3：L3 领取（队首 pending → running）。空载荷：领取不接受任何
                # 参数，任务由队列顺序决定，参数只可能被用来越权挑任务。业务拒绝（队首载荷
                # 未通过领取侧校验）以 trading/invalid-operation 如实回，并经 core 落
                # critical 告警——**拒绝而不是跳过**（规格 §10.3：队列即攻击面）。
                _takes_no_payload(endpoint, payload)
                provider = core.get("research-tasks-claim")
                if provider is None:
                    raise WorkbenchError("Core bridge unavailable")
                try:
                    value = provider()
                except compute.ComputeError as error:
                    return {"ok": False, "error": {"code": "trading/invalid-operation",
                                                   "message": str(error), "details": {}}}
                return {"ok": True, "value": value}
            if endpoint == "research-tasks-report":
                # WP15 任务 3：L3 回报（成功 → done；失败 → attempts+1，达上限 failed + 告警）。
                # 载荷只有结果三件套，没有「改任务」「换载荷」的位置；``ok`` 的真布尔校验在
                # compute（真值判断会把 "false" 记成 done，队列里最不该含糊的字段）。
                _check_fields(endpoint, payload, RESEARCH_TASKS_REPORT_FIELDS)
                provider = core.get("research-tasks-report")
                if provider is None:
                    raise WorkbenchError("Core bridge unavailable")
                try:
                    value = provider(payload.get("task_id"), payload.get("ok"),
                                     payload.get("result_ref"), payload.get("err"))
                except compute.ComputeError as error:
                    return {"ok": False, "error": {"code": "trading/invalid-operation",
                                                   "message": str(error), "details": {}}}
                return {"ok": True, "value": value}
            if endpoint == "research-tasks-list":
                # WP15 任务 3：队列只读列表（**有意不进 MCP 工具面**：执行体不需要「看清单」
                # 这个动作，而人要看队列有 Web；排除后端点工具集仍与端点清单对平）。
                _check_fields(endpoint, payload, RESEARCH_TASKS_LIST_FIELDS)
                provider = core.get("research-tasks-list")
                if provider is None:
                    raise WorkbenchError("Core bridge unavailable")
                try:
                    value = provider(payload.get("status"), payload.get("limit", 50))
                except compute.ComputeError as error:
                    return {"ok": False, "error": {"code": "trading/invalid-operation",
                                                   "message": str(error), "details": {}}}
                return {"ok": True, "value": value}
            if endpoint in ANALYTICS_ENDPOINTS:
                _check_fields(endpoint, payload, ANALYTICS_ENDPOINTS[endpoint])
                provider = analytics.get(endpoint)
                if provider is None:
                    raise WorkbenchError("Analytics provider unavailable")
                return caches.cached(endpoint, payload, force,
                                     lambda: provider(payload, force),
                                     "trading/analytics-unavailable",
                                     payload_error_types=(compute.PayloadError,))
            if endpoint == "audit":
                # rpc.js:132-145：空载荷；trades 取不到时仍给出信号/响应链路
                _takes_no_payload(endpoint, payload)
                mode = store_access.snapshot(home)["mode"]
                trades = {"trades": []}
                provider = analytics.get("trades")
                if provider is not None:
                    try:
                        trades = provider({"mode": mode, "limit": 100}, False)
                    except Exception:  # noqa: BLE001 —— 与 rpc.js:140-141 的空 catch 同义
                        trades = {"trades": []}
                return {"ok": True, "value": audit_chain.build_audit_chain(
                    store_access.snapshot(home), trades)}
            if endpoint in ("plan", "schedule", "reconcile", "pipeline"):
                # rpc.js:172-181：只读端点经 trading_core 子命令取数，plan 并入当前 mode
                _takes_no_payload(endpoint, payload)
                name = f"snapshot-{endpoint}"
                if name not in core:
                    raise WorkbenchError("Core bridge unavailable")

                def produce(name=name, endpoint=endpoint):
                    value = core[name]()
                    if endpoint == "plan":
                        return {**value, "mode": store_access.snapshot(home)["mode"]}
                    return value

                return caches.cached(endpoint, payload, force, produce, "trading/core-unavailable")
            if endpoint == "factors-history":
                # WP7：因子快照历史（服务定时收集的只读面板数据），与 plan/schedule/reconcile
                # 同走 core 桥 + TTL 缓存；limit 区间校验在 compute.factors_history
                # （ComputeError 交 cached() 落成 trading/core-unavailable）。
                _check_fields(endpoint, payload, FACTORS_HISTORY_FIELDS)
                provider = core.get("factors-history")
                if provider is None:
                    raise WorkbenchError("Core bridge unavailable")
                return caches.cached(endpoint, payload, force,
                                     lambda: provider(payload.get("limit")),
                                     "trading/core-unavailable")
            if endpoint == "sentiment-history":
                # WP11 任务 3：情绪快照历史/摘要（服务定时采集的只读面板数据），与
                # factors-history 同构：字段白名单 → core 桥 → TTL 缓存；limit 区间校验在
                # compute.sentiment_history（ComputeError 交 cached() 落 trading/core-unavailable）。
                _check_fields(endpoint, payload, SENTIMENT_HISTORY_FIELDS)
                provider = core.get("sentiment-history")
                if provider is None:
                    raise WorkbenchError("Core bridge unavailable")
                return caches.cached(endpoint, payload, force,
                                     lambda: provider(payload.get("symbol"),
                                                      payload.get("limit")),
                                     "trading/core-unavailable")
            if endpoint == "plan-execute":
                # rpc.js:183-210：唯一受约束执行入口；校验通过后原子写指令文件即返回
                _check_fields(endpoint, payload, PLAN_EXECUTE_FIELDS)
                # rpc.js:189 ``payload.action ?? "execute"``：只有 null/undefined 才兜底，
                # ``""`` 必须落到 Unknown plan-execute action（不能像 ``or`` 那样被吞掉）。
                action = payload.get("action")
                if action is None:
                    action = "execute"
                type_ = EXECUTE_ACTIONS.get(action)
                if not type_:
                    raise WorkbenchError(f"Unknown plan-execute action: {action}")
                command_payload = {}
                if type_ == "execute_plan":
                    plan_hash = payload.get("plan_hash")
                    if not isinstance(plan_hash, str) or not plan_hash:
                        raise WorkbenchError("plan-execute requires plan_hash")
                    current = store_access.snapshot(home)["mode"]
                    if payload.get("expected_mode") == "live":
                        raise WorkbenchError("已移除实盘模式：本平台仅支持本地模拟盘执行（expected_mode 需为 sim）")
                    if payload.get("expected_mode") != current:
                        raise WorkbenchError(
                            f"模式已变化：期望 {payload.get('expected_mode')}，当前 {current}，请刷新后重试")
                    command_payload["plan_hash"] = plan_hash
                    command_payload["expected_mode"] = payload.get("expected_mode")
                elif type_ == "cancel_plan" and isinstance(payload.get("plan_hash"), str):
                    command_payload["plan_hash"] = payload["plan_hash"]
                # WP19 第四组：**人工触发**的时段闸门（与 trade_place/trade_modify 的
                # 时段闸门同一事实源 trading_core.sessions）。放在模式/口令校验之后
                # （既有错误消息优先）、写指令文件之前（拒绝时零指令落盘）。
                # 自动执行链（autopilot.auto_execute）不经本端点：它自己写同形指令文件，
                # 时段约束由守卫 9 的执行窗口把关——这里只挡「人点的那一下」。
                # 注入的 trade 替身没有该方法时跳过（测试替身只验路由；见 guard 判定）。
                guard = getattr(trade, "plan_session_refusal", None)
                if guard is not None and type_ == "execute_plan":
                    refusal = guard(command_payload.get("plan_hash"))
                    if isinstance(refusal, str) and refusal:
                        return {"ok": False, "error": {"code": trading.SESSION_GATE_CODE,
                                                       "message": refusal,
                                                       "details": {}}}
                # 口令字段到此为止：绝不进入 command_payload（规格 §5.2 P3）
                nonce = compute.write_command(write_home, type_, command_payload)
                return {"ok": True, "value": {"queued": True, "nonce": nonce, "action": action}}
            if endpoint == "trade_place":
                # WP7 任务 3：受约束交易写路径——闸门（模式→风控 8 规则→kill→业务确认）
                # 在 server/trading.py，唯一触达 broker 的放行方式是 Web 确认卡片批准。
                # **响应可能是长阻塞**：live 下确认 TTL=120s（store_access.CONFIRM_TTL_MS，
                # 到期自动拒绝 fail-closed），HTTP 路由经 asyncio.to_thread 阻塞等判决。
                # 与 preset 的关系：agent.cordis.yml 的 quant-platform-mcp 行
                # toolCallTimeoutMs=120000 与确认 TTL 同值——模型侧会在 120s 先看到
                # 工具超时，而闸门继续等到 TTL 到期按拒绝收尾，订单绝不会在无批准下
                # 提交；任务 5（一键安装）建议把该行调到 180000 留出作答余量。
                # 与 plan-execute 同类：动作端点不进 ENDPOINT_SHAPE/CACHE_TTL_MS 表
                # （写操作与实时查询一律 TTL 0，不落任何缓存）。
                _check_fields(endpoint, payload, TRADE_PLACE_FIELDS)
                return trade.place(payload)
            if endpoint == "trade_modify":
                # 同上：完整闸门链 + Web 确认；改单在 broker 层=撤旧+重下（TOOL-LIMITS）
                _check_fields(endpoint, payload, TRADE_MODIFY_FIELDS)
                return trade.modify(payload)
            if endpoint == "trade_cancel":
                _check_fields(endpoint, payload, TRADE_CANCEL_FIELDS)
                return trade.cancel(payload)
            if endpoint in ("account_positions", "account_orders", "account_funds"):
                # 账户查询：只受模式约束直通 broker（mode 缺省读模式文件）；
                # broker 异常在闸门内信封化为 trading/broker-unavailable，不 500。
                _check_fields(endpoint, payload, ACCOUNT_QUERY_FIELDS)
                return getattr(trade, endpoint.replace("account_", ""))(payload.get("mode"))
            if endpoint in OPENAPI_TRADE_FIELDS:
                # WP8 任务 3：OpenAPI 交易只读端点（6 个）——载荷白名单在这里拒，模式
                # 约束与通道路由在 trade._read（broker 缺 OpenAPI 通道时信封为
                # trading/openapi-unavailable，指引 scripts/futu_auth.py --openapi）。
                # 实时直通：不进 caches.cached（TTL 0，与 account_* 同类）。
                _check_fields(endpoint, payload, OPENAPI_TRADE_FIELDS[endpoint])
                return getattr(trade, endpoint)(payload)
            if endpoint == "push_status":
                # WP8 任务 6：推送状态（读，TTL 0）——与 /healthz 的 push 字段同一实现
                # （futu_push.safe_status），因此两处不可能给出不同事实。
                _takes_no_payload(endpoint, payload)
                return {"ok": True, "value": futu_push.status_view(push)}
            if endpoint in ("push_subscribe", "push_unsubscribe"):
                # WP8 任务 6：订阅管理（**非交易**：只改本地连接订阅意图，不改模式、不过
                # 风控、不产生订单）。推送未启用/未接线 → trading/push-unavailable（如实拒绝）；
                # 载荷非法（未知通道/非列表/kline 内键）→ trading/invalid-operation。
                _check_fields(endpoint, payload, PUSH_SUBSCRIBE_FIELDS)
                action = "subscribe" if endpoint == "push_subscribe" else "unsubscribe"
                try:
                    intent = futu_push.apply_subscription(push, action, payload)
                except futu_push.PushUnavailable as error:
                    return {"ok": False, "error": {"code": futu_push.PUSH_UNAVAILABLE_CODE,
                                                   "message": str(error)[:300],
                                                   "details": {}}}
                except ValueError as error:
                    return {"ok": False, "error": {"code": "trading/invalid-operation",
                                                   "message": str(error)[:300],
                                                   "details": {}}}
                return {"ok": True, "value": {"enabled": True, "action": action,
                                              "intent": intent}}
            if endpoint == "openapi_config":
                # WP8 任务 7：设置页凭据读/写。空载荷=读状态（与 GET 专用路由同一实现）；
                # 带载荷=保存——校验失败抛 WorkbenchError 落 trading/invalid-operation
                # （与其他端点同形的业务失败信封），成功返回保存后的状态快照。
                _check_fields(endpoint, payload, OPENAPI_CONFIG_FIELDS)
                if payload:
                    return {"ok": True, "value": settings_api.save_config(home, payload)}
                return {"ok": True, "value": settings_api.get_config_status(home)}
            if endpoint == "openapi_test":
                # WP8 任务 7：连通性测试——用**已保存**凭据发一次真实 trading-days GET；
                # 失败信封（trading/openapi-unavailable）由 settings_api 给出，原样透传。
                _check_fields(endpoint, payload, OPENAPI_TEST_FIELDS)
                return settings_api.test_connectivity(home)
            if endpoint == "openapi_oauth":
                # WP8：OAuth 2.1+PKCE 授权流程管理（start/status/cancel）。生命周期
                # （注册 client/PKCE/回调 listener/换 token/落盘）在 oauth_flow，本层
                # 只路由；业务失败（非法 action/注册被拒/端口占用）由 handle_action
                # 抛 WorkbenchError → 下方统一落 invalid-operation 信封。
                _check_fields(endpoint, payload, OPENAPI_OAUTH_FIELDS)
                return {"ok": True, "value": oauth_flow.handle_action(home, payload)}
            if endpoint == "auto_pipeline":
                # WP10 任务 2：自动流水线设置读/写。空载荷=读有效配置（与 GET 专用路由
                # 同一实现）；带载荷=校验并原子写——校验失败抛 WorkbenchError 落
                # trading/invalid-operation，**文件零改动**（先校验后落盘）。
                _check_fields(endpoint, payload, AUTO_PIPELINE_FIELDS)
                if payload:
                    return {"ok": True,
                            "value": settings_api.save_auto_pipeline(home, payload)}
                return {"ok": True, "value": settings_api.get_auto_pipeline(home)}
            if endpoint in futu_data.FUTU_TOOLS or endpoint in futu_data.DATAPLANE_ENDPOINTS:
                # WP8 富途实时直通：skills 需要而本地无缓存的数据由服务端实时经富途获取。
                # WP12 任务 4 起路由门同时覆盖**数据面端点**（DATAPLANE_ENDPOINTS）：
                # 它们只在 openapi 通道有实现（mcp 通道如实拒绝，见 futu_data._fetch_mcp）。
                # 浅白名单在这里拒（与其他端点同形），深校验（code 归一/必填/内键/上游
                # 陷阱如 option_screen 的 field_filter）在 futu_data 数据方法里。
                # 通道（mcp|openapi）与 TTL 缓存（基本五类的 value 层缓存）都在
                # futu_data.handle 内解决——本层只透传，不经 caches.cached。
                _check_fields(endpoint, payload, FUTU_FIELDS[endpoint])
                if force:
                    # ``refresh`` 旁路透传：TTL 端点在 FutuData 内识别 _refresh 重取
                    payload = {**payload, "_refresh": True}
                return futu.handle(endpoint, payload)
            if endpoint == "series":
                _check_fields(endpoint, payload, SERIES_FIELDS)
                # series.js:28 的解构默认只在 undefined 时生效：null/"" 交给 compute.series
                # 报 Invalid period（不能用 ``or`` 兜底，否则非法值被静默改成 "5m"）。
                period = payload["period"] if "period" in payload else "5m"
                limit = payload["limit"] if "limit" in payload else 300
                return caches.cached(
                    endpoint, payload, force,
                    lambda: series(payload.get("ticker"), period, limit),
                    "trading/series-unavailable")
            raise WorkbenchError("Unknown workbench operation")
        except WorkbenchError as error:
            # rpc.js:226-228：业务失败一律 200 + 失败信封，不抛 HTTP 5xx
            return {"ok": False, "error": {"code": "trading/invalid-operation",
                                           "message": str(error), "details": {}}}

    return handle


def _config_surface(config):
    """``service.mcp_surface``（部署级缺省）→ 表面模式；缺键/非字符串返回 ``None``。

    与 ``read_service_cfg``（host/port）同一套「读配置但容错」口径：坏值不让平台起不来，
    但**拼错的值**不在这里吞掉——它交给 ``mcp_discovery.resolve_surface`` 判定，非法取值
    直接抛错（静默退回某个模式会让「切了没生效」变成查不出的运维事故）。
    """
    if not isinstance(config, dict):
        return None
    # 两种形状都接受：整份 ``trading-platform.json``（有 "service" 节）与
    # ``config.load_config`` 的**扁平**返回（键直接是 mcp_surface）。2026-09-21 修。
    service = config.get("service")
    if not isinstance(service, dict):
        service = config
    value = service.get("mcp_surface")
    return value if isinstance(value, str) and value.strip() else None


def create_app(home=None, dist=None, config=None, analytics=None, series=None, core=None,
               scheduler=None, futu=None, push=None, mcp_surface=None):
    """组装 FastAPI 应用（沿用 Node 原实现已退役的组装顺序：一份 handle 共享）。

    ``scheduler``（WP7 任务 1）：传入即用（测试注入替身/禁用）；None 才建真调度器
    （``Scheduler(build_tick(home), interval=60.0)``），lifespan 启停、/healthz 上报。

    ``push``（WP8 任务 4）：富途 WS 推送运行时（``futu_push.PushRuntime``，测试注入替身
    即可离线）。缺省按 home 建一个——**只有** ``futu_channel=openapi`` 且 OpenAPI 凭据
    可用时才真正建连接，否则 lifespan 零副作用、``/healthz`` 如实报 ``enabled:false``。
    ``futu`` 注入口用于把同一个行情快照缓存接进直通层（``rt_quote`` 可命中推送数据）；
    缺省按 home 建 ``FutuData`` 并挂上 ``push.quote_cache``。

    ``mcp_surface``（规格 FR-TOOLS-003 / §10 决策 3）：MCP 工具面模式
    ``discovery``（缺省；少量直连 + ``list_tools``/``call_tool`` 两个发现入口）或
    ``direct``（116 件全量直暴露，向后兼容）。**切换只改一个环境变量**
    ``QUANT_MCP_SURFACE``（配置项 ``service.mcp_surface`` 可作部署级缺省）；
    显式入参优先，供测试在同一进程里分别装配两种模式。解析结果记在
    ``app.state.mcp_surface``，非法取值由 ``mcp_discovery.resolve_surface`` 抛错。
    """
    if home is None:
        home = os.environ.get("DSH_HOME") or str(Path.home() / ".dsh")
    home = str(home)
    # SQLite 持久化层（v3_db）：**装配即初始化**——建表 + 迁移既有 JSONL/JSON 台账（幂等，
    # 不删原文件）。init_db 契约上不抛异常：库不可写时返回 ok=false + error，各接口回退到
    # 原文件只读路径，服务照常启动（绝不让一块台账把平台带崩）。
    db_state = v3_db.init_db(home)
    root = Path(dist if dist is not None else DEFAULT_DIST)
    config = load_config(home) if config is None else config
    surface = mcp_discovery.resolve_surface(
        mcp_surface if mcp_surface is not None else _config_surface(config))
    push = push if push is not None else futu_push.PushRuntime(home=home)
    if futu is None:
        futu = futu_data.FutuData(home=home, push=push.quote_cache)
    handle = create_handler(home, analytics=analytics, series=series, core=core, futu=futu,
                            push=push)
    endpoints = store_access.endpoints()
    if scheduler is None:
        # 延迟导入：注入替身的调用（绝大多数测试）不必承担 trading_core 的导入
        # （与 compute._load_write_command 的惰性口径一致）。
        from server import scheduler as scheduler_module
        scheduler = scheduler_module.Scheduler(scheduler_module.build_tick(home), interval=60.0)

    # MCP 工具面（WP6 补遗 D + WP7 + WP8）：56 工具注册进 MCPServer，端点工具与 HTTP 面
    # 共用同一个 handle 实例（规格 §5.2 R6 的结构保证），维护工具走 store_access 的
    # home 绑定门面。
    # 52 个 HTTP 端点里 ``confirm-decide`` **有意不进工具面**（人工决定通道，见 mcp_tools）。
    #
    # discovery 模式（规格 FR-TOOLS-003）下这 77 件仍会注册（引用同一批绑定对象），随后由
    # ``mcp_discovery.register`` 从注册面**移出**——省的是 ``tools/list`` 的 schema 成本，
    # 能力一件不少（``call_tool`` 转发的还是同一批 ``BoundTool.fn``）。
    mcp_store_api = mcp_tools.StoreApi(home)
    mcp_server = MCPServer(name=mcp_tools.SERVER_NAME, version=mcp_tools.SERVER_VERSION)
    bound_tools = mcp_tools.register(mcp_server, handle, mcp_store_api)
    # json_response=True 对齐 Node 版 enableJsonResponse：无 SSE 依赖，普通 JSON 响应。
    mcp_app = mcp_server.streamable_http_app(json_response=True)

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        """主 app lifespan 里并入 SDK 的 lifespan（session manager 的 task group）。

        ``streamable_http_app()`` 返回的 Starlette app 自带
        ``lifespan=lambda app: session_manager.run()``；不进入它，MCP 会话管理器从未启动，
        ``/mcp`` 的每个请求都会因 ``self._task_group is None`` 失败。SDK 的
        ``StreamableHTTPSessionManager.run()`` 每个实例只能进一次，因此进程内每个端点一个
        MCPServer（``app.state.mcp`` 与只读面 ``app.state.mcp_ro``），由 uvicorn 的 lifespan
        驱动（两个独立的 session manager 实例，各自进一次）。

        WP7 任务 1：同处启停服务内调度器——start 在 MCP lifespan 之前，stop 放
        finally（MCP 启动失败也要停线程）；stop 自带 join，优雅退出不悬挂。

        WP8 任务 4：同处启停富途 WS 推送（行情 + 交易）——``push.start()`` 只在
        ``futu_channel=openapi`` 且凭据可用时建连接，否则立即返回 False（零副作用）；
        stop 放 finally（MCP 启动失败也要断开推送连接）。
        """
        _app.state.scheduler.start()
        try:
            await _app.state.push.start()
            # 三个 MCP 端点各自的 session manager 都要在 lifespan 里启动（/mcp、/mcp/ro、/mcp/chat）。
            async with mcp_app.router.lifespan_context(mcp_app), \
                    mcp_ro_app.router.lifespan_context(mcp_ro_app), \
                    mcp_chat_app.router.lifespan_context(mcp_chat_app):
                yield
        finally:
            await _app.state.push.stop()
            _app.state.scheduler.stop()
            # WP8：OAuth 授权流程的在途回调 listener 一并收尾（无流程时零副作用）
            oauth_flow.shutdown_all()

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.state.home = home
    app.state.v3_db = db_state
    app.state.dist = str(root)
    app.state.config = config
    app.state.handle = handle
    app.state.scheduler = scheduler
    app.state.push = push
    app.state.futu = futu
    app.state.mcp = mcp_server
    app.state.mcp_app = mcp_app
    app.state.mcp_tools = bound_tools

    @app.exception_handler(Exception)
    async def unhandled(_request, error):
        """500 兜底（Node 原实现已退役）：任何未预期异常都回 ``trading/internal`` 信封。

        Starlette 默认的回退是 ``PlainTextResponse("Internal Server Error")``，那会让
        前端 ``response.json()`` 解析失败并显示解析器原始错误；这里显式接管成同形信封。
        """
        return error_envelope("trading/internal", str(error)[:300], 500)

    def check_auth(authorization, query_token=None, cookie_token=None):
        """令牌校验：``Authorization: Bearer`` > ``?token=`` > ``trading_token`` Cookie。

        2026-09-21 增补（局域网访问）：支持**一次性链接** ``…/?token=<t>``——方便在手机/
        另一台机器直接打开工作台（前端会在加载后立刻把令牌写进 localStorage 并用
        ``history.replaceState`` 从地址栏抹掉，见 ``services/api.js``）。
        查询串令牌的**已知代价**（如实写在这里，不假装没有）：首次请求的 URL 可能落入
        反向代理/访问日志，也可能在抹除前被截图或分享。故只作"一次性入口"，长期使用请
        在页面右上角填写（走 localStorage + Authorization 头）；不在 URL 里放长期令牌。
        """
        token = config.get("token")
        if not token:
            return True
        if authorization == f"Bearer {token}":  # Node 原实现（已退役）的 authorized
            return True
        if isinstance(query_token, str) and query_token == token:
            return True
        return cookie_token == token

    @app.middleware("http")
    async def guard(request, call_next):
        """认证（Node 原实现的认证顺序：healthz 豁免 → /mcp 与 /api/* 需 token）。

        体上限刻意不在这里判：Node 原实现的 413 只在 ``/api/wb/*`` 分支内、且在白名单与
        content-type 之后生效（否则白名单外请求会先撞 413，静态请求也会被请求头误伤）。
        """
        route = request.url.path
        # ``/mcp`` 的判定必须是「等值或前缀」：SDK 目前只注册裸 ``/mcp``，但将来若挂到
        # ``/mcp/<sub>`` 子路径，纯等值判定会让那些请求绕过鉴权直接落到路由层。
        protected = route.startswith("/api/") or route == "/mcp" or route.startswith("/mcp/")
        if protected and not check_auth(request.headers.get("authorization"),
                                        request.query_params.get("token"),
                                        request.cookies.get("trading_token")):
            # Node 原实现（已退役）：token 缺失/不匹配 → 401 trading/unauthorized
            return error_envelope("trading/unauthorized", "需要 Bearer token", 401)
        response = await call_next(request)
        # 令牌可能出现在 URL（一次性链接）→ 禁止把带令牌的地址经 Referer 泄给任何第三方；
        # 同时禁止被中间缓存留存。两行头对正常使用无影响。
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault("Cache-Control", "no-store")
        return response

    @app.api_route("/healthz", methods=list(ALL_METHODS))
    async def healthz():
        """Node 原实现（已退役）：豁免认证的存活探针（不判方法，任何方法同响应）。

        WP7 任务 1：附带调度器存活态——``alive`` 线程是否在跑，``last_error`` 最近一次
        tick 异常记录（成功不清除，None 即从未出错）。截断 ≤300 字符对齐既有
        ``str(error)[:300]`` 惯例；全量 traceback 属于日志语义，这里只留故障存在性的证据。

        WP8 任务 4：附带 ``push``（行情/交易两条 WS 的 connected/已鉴权/最后消息时间/
        重连次数/最后错误）。推送是旁路加速，``status()`` 的任何异常都被
        ``futu_push.safe_status`` 收敛成同形状的失败态——**绝不影响 healthz 主字段**。
        """
        last_error = scheduler.last_error
        return {"ok": True, "mode": read_mode(home),
                "scheduler": {"alive": bool(scheduler.alive),
                              "last_error": None if last_error is None else str(last_error)[:300]},
                "push": futu_push.safe_status(push)}

    @app.get("/api/wb/openapi_config")
    async def openapi_config_read():
        """WP8 任务 7：GET 读凭据配置状态（POST 空载荷同实现）。

        认证由 /api/* 中间件统一判定（token 已配置时必须 Bearer）。阻塞文件读经
        asyncio.to_thread 让出事件循环（有意差异 4）。注册在 ``/api/wb/{endpoint}``
        之前：单段 GET 不再落到「仅 POST」的 405 兜底；响应由 settings_api 保证
        不含私钥 PEM 原文与完整 app_key。
        """
        return JSONResponse(content={"ok": True, "value": await asyncio.to_thread(
            settings_api.get_config_status, home)})

    @app.get("/api/wb/auto_pipeline")
    async def auto_pipeline_read():
        """WP10 任务 2：GET 读 auto_pipeline 有效配置（POST 空载荷同实现）。

        认证由 /api/* 中间件统一判定（token 已配置时必须 Bearer）。阻塞文件读经
        asyncio.to_thread 让出事件循环（与 openapi_config 同口径）。与它一样注册在
        ``/api/wb/{endpoint}`` 之前：单段 GET 不再落到「仅 POST」的 405 兜底。
        页面拿到的是**生效值**（缺省补全后），不是文件里的覆盖层原文。
        """
        return JSONResponse(content={"ok": True, "value": await asyncio.to_thread(
            settings_api.get_auto_pipeline, home)})

    @app.post("/api/wb/{endpoint}")
    async def workbench(endpoint: str, request: Request):
        """Node 原实现（已退役）：白名单 → content-type → 体上限 → JSON → handle。"""
        if endpoint not in endpoints:
            # 白名单 404 先于 handle（规格 §5.1 A7 封闭性）
            return error_envelope("trading/unknown-endpoint", f"未知端点 {endpoint}", 404)
        content_type = request.headers.get("content-type", "").split(";")[0].strip()
        declared_body = request.headers.get("content-length")
        # 空 body 的 POST 按空载荷处理（E2E 缺陷 5，2026-09-17）：只读端点
        # （如 ``openapi_config``）在浏览器/脚本里用 POST 探测时既没 body 也没 Content-Type，
        # 严格回 415 等于「读都读不到」。没有内容就没有「媒体类型不对」可言——有 body 却
        # 声明成非 JSON 仍是 415（下面那条分支），载荷合法性仍由端点自己判（fail-closed）。
        if content_type != "application/json" and not (
                content_type == "" and declared_body in (None, "0")):
            return error_envelope("trading/invalid-operation", "Expected application/json", 415)
        declared = declared_body  # 同一次读取，避免两处各查一遍 header
        if declared and declared.isdigit() and int(declared) > MAX_PAYLOAD:
            # 快路径：声明就超限时不必读体（Node 原实现 collectBody 同样先看 content-length）
            return error_envelope("trading/payload-too-large", "请求体超过 1MB 上限", 413)
        body = bytearray()
        # Q-3：按块计数，超限立即返回，不先把整个体读进内存
        # （chunked 传输没有 content-length，只能靠边读边数）。
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > MAX_PAYLOAD:
                return error_envelope("trading/payload-too-large", "请求体超过 1MB 上限", 413)
        try:
            payload = json.loads(bytes(body).decode("utf-8") or "{}")
        except (json.JSONDecodeError, UnicodeDecodeError) as error:
            return error_envelope("trading/invalid-operation",
                                  f"请求体不是合法 JSON：{error}", 400)
        if not isinstance(payload, dict):
            return error_envelope("trading/invalid-operation", "Expected an object payload", 400)
        # 阻塞取数让出事件循环：响应与 Node 一致，只是不阻塞其他请求（有意差异 4）
        return JSONResponse(status_code=200, content=await asyncio.to_thread(handle, endpoint,
                                                                            payload))

    @app.api_route("/api/wb/{rest:path}", methods=list(ALL_METHODS))
    async def workbench_fallback(rest: str, request: Request):
        """Node 原实现（已退役）的兜底：方法错误 → 405；多段/含斜杠路径 → 404。

        单段的合法 POST 由上一条路由吃掉，这里只接单段以外的形态：
          * 非 POST → 405「仅 POST」（Node 原实现先判方法再判白名单）；
          * POST 但 ``rest`` 含 ``/``（``a/b``、``snapshot/``、空串）→ 404 unknown-endpoint
            （Node 原实现的 ``^[a-z-]+$`` 判定）。
        """
        if request.method != "POST":
            return error_envelope("trading/method-not-allowed", "仅 POST", 405)
        return error_envelope("trading/unknown-endpoint", f"未知端点 {rest}", 404)

    # ── V3 控制台 API（/api/v3/*）──────────────────────────────────────────────
    # 与既有 /api/wb/* 共存：同样复用上面那一份 handle + bound_tools（同一数据路径，
    # 不新造第二事实源）。V3 页面只读；执行入口仍在工作台 Web。
    v3_tools = {tool.definition.name: tool for tool in bound_tools}

    def _raw_v3_run(name, payload=None):
        """按名调用既有工具面，返回原始信封 {ok, value|error}（不抛异常）。"""
        tool = v3_tools.get(name)
        if tool is None:
            return {"ok": False, "error": {"code": "v3/unknown-tool", "message": f"未知工具 {name}"}}
        try:
            return tool.run(payload or {})
        except Exception as error:  # noqa: BLE001 —— 与工具面口径一致：失败进 error 信封
            return {"ok": False, "error": {"code": "v3/tool-failed", "message": str(error)[:300]}}

    # 富途限流治理（v3_ratelimit = 全站唯一实现）：V3 子模块的**只读**取数里凡是触达富途的
    # 工具（或 HTTP-only 端点）都过 limiter——令牌桶限速 + 并发上限 + 同键单飞 + 限流退避重试
    # + 连续限流冷却；重试耗尽返回统一 `futu/rate-limited` 信封（不再是「取数失败…errcode=439」
    # 那种会被误读成「没有数据」的泛化错误）。本地台账类工具（plan/equity/audit/schedule/…）
    # 与**全部写/交易端点**原样直通（写端点永不在富途只读集合内）。
    _futu_limiter = v3_ratelimit.get_limiter()

    def v3_run(name, payload=None):
        """V3 子模块取数入口：富途只读工具过全局限流器，其余原样直通。"""
        tool = v3_tools.get(name)
        endpoint = getattr(getattr(tool, "definition", None), "endpoint", None) or name
        if not v3_ratelimit.is_futu_endpoint(endpoint):
            return _raw_v3_run(name, payload)
        return v3_ratelimit.futu_run(_futu_limiter, endpoint, payload,
                                     lambda: _raw_v3_run(name, payload))

    # V3 子模块自动接线（分析 / 运维 / 外部数据源 / 密钥 / 行情 / 研报）：
    # 各自提供 register(app, v3_run, home[, wb_http])；wb_http 为既有 HTTP 端点面的处理器
    # （仅供 HTTP-only 读端点使用，例如研究值勤队列 research-tasks-list）。
    def _wb_http(endpoint, payload=None):
        # 与 v3_run 同一份限流口径：HTTP-only 端点里触达富途的（如数据面 info_rehab）同样受治理。
        return v3_ratelimit.futu_run(_futu_limiter, endpoint, payload,
                                     lambda: handle(endpoint, payload or {}))

    for _v3_module in ("v3_market", "v3_risk", "v3_credentials", "v3_research",
                       "v3_analytics", "v3_ops", "v3_sources", "v3_nlp",
                       # 2026-09-20：三市场时段、通用降级链与数据源状态、成交质量、行业暴露
                       "v3_market_calendar", "v3_fallback", "v3_quality", "v3_industry",
                       # 2026-09-20：规格 FR-GATEWAY-002（SDK JSON-RPC 会话通道）与
                       # FR-GATEWAY-003/004（Headless Runner + 调度触发 + 外部熔断）。
                       # 两者都只暴露**只读**端点 + 一个需人工口令的会话下发端点，
                       # 且各自带写/交易工具白名单；注册顺序在静态兜底之前。
                       "v3_sdk", "v3_headless",
                       # 单大脑架构（pi.dev）：8 维全量证据包 + 决策事后校准 + Pi 大脑适配器
                       "v3_dossier", "v3_calibration", "pi_brain",
                       # 本地多市场 SQLite 模拟交易引擎与全机会自动交易管道（10 万 CNY 共享资金池）
                       "v3_paper",
                       # 2026-09-20：规格 §8.3 监控落地——Prometheus 文本出口 ``/metrics``。
                       # 必须排在下面的 ``/{path:path}`` 静态兜底之前注册，否则会被 SPA
                       # 兜底当成静态路径吃掉（返回 index.html，而不是指标文本）。
                       "observability"):
        try:
            _module = importlib.import_module(f"server.{_v3_module}")
        except ModuleNotFoundError:
            continue
        _register = getattr(_module, "register", None)
        if not callable(_register):
            continue
        # 按**参数名**注入：v3_sources.register 的第 4 参是 deps（测试注入用），
        # 位置传参会破坏它的语义，因此只认显式声明 wb_http 的模块。
        import inspect

        if "wb_http" in inspect.signature(_register).parameters:
            _register(app, v3_run, home, wb_http=_wb_http)
        else:
            _register(app, v3_run, home)

    @app.get("/api/v3/overview")
    async def v3_overview(market: str = ""):
        """V3 系统概览：台账权益/持仓/今日成交/冻结计划/调度心跳/数据源健康/推送状态。

        ``?market=SH|HK|US``（缺省不过滤，与历史完全一致）：``positions`` 按账户市场过滤、
        ``plan.plans`` 按目标标的市场过滤、``deals_today`` 按账户市场过滤（2026-09-20 加强，
        口径与 positions 同一份）；``equity`` 是**单一台账**（跨市场不可拆）→ 保留
        原值并在 ``sections.market_scoped`` 里说明。过滤实现在 ``server.v3_ops``。
        """
        wanted = {
            "equity": ("equity", {"window": 60}),
            "positions": ("positions", {}),
            "deals_today": ("deals_today", {}),
            "plan": ("plan", {}),
            "schedule": ("schedule", {}),
            "sources": ("sources", {}),
            "snapshot": ("snapshot", {}),
            "push_status": ("push_status", {}),
        }

        def collect():
            from concurrent.futures import ThreadPoolExecutor

            out = {}
            errors = []

            def _run_one(item):
                key, (tool, payload) = item
                return key, tool, v3_run(tool, payload)

            with ThreadPoolExecutor(max_workers=len(wanted), thread_name_prefix="v3-ov") as pool:
                for key, tool, envelope in pool.map(_run_one, wanted.items()):
                    if envelope.get("ok"):
                        out[key] = envelope.get("value")
                    else:
                        out[key] = None
                        errors.append({"tool": tool, "error": envelope.get("error")})
            return out, errors

        values, errors = await asyncio.to_thread(collect)
        paper_summary = await asyncio.to_thread(lambda: paper_trading.get_engine(home).account_summary())
        content = {
            "ok": True,
            "mode": read_mode(home),
            "trading_engine": "local_paper_sqlite",
            "paper_account": paper_summary,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "source": "platform/v3（本地 SQLite 模拟盘 + 平台工具面）",
            **values,
            "errors": errors,
        }
        if str(market or "").strip():
            from server import v3_ops as _v3_ops
            from server import v3_universe as _v3_universe

            code = _v3_universe.normalize_market(market)
            if code is None:
                return JSONResponse(status_code=200, content={
                    "ok": False,
                    "error": {"code": "market/bad-market",
                              "message": "market 需为 SH / HK / US"},
                })
            positions, positions_stats = _v3_ops.filter_grouped_value(
                values.get("positions"), code, note="positions 按账户市场过滤（不跨市场合并）")
            plan_value, plan_stats = _v3_ops.filter_plan_value(
                values.get("plan"), code, note="plan.plans 按 target 标的市场过滤")
            # deals_today 同样按市场过滤（2026-09-20 加强）：口径是 accounts/链名 → 市场，
            # 与 positions 复用**同一份** v3_quality.MARKET_TRD_CODES + v3_universe
            # （market_of_account_label），不另造第二套映射。不传 market 时整段不执行，
            # 行为与历史完全一致。
            deals_value, deals_stats = _v3_ops.filter_deals_value(
                values.get("deals_today"), code)
            content["market"] = code
            content["positions"] = positions
            content["plan"] = plan_value
            content["deals_today"] = deals_value
            content["filter"] = {"positions": positions_stats, "plan": plan_stats,
                                 "deals": deals_stats}
            content["sections"] = {"market_scoped": {
                "market": code,
                "positions": "按账户市场（数值 market_id / 市场链名）过滤，不跨市场合并",
                "plan": "plans 只保留 target 含该市场标的的计划（target 原样不裁剪）",
                "equity": "equity 为台账口径，未按市场拆分（本地模拟台账不分市场）",
                "deals_today": "已按账户市场过滤：只保留分组 market 属于该市场的成交"
                               "（口径同 positions——v3_quality.MARKET_TRD_CODES + "
                               "v3_universe.market_of_account_label；filter.deals 里 "
                               "kept/excluded 是成交笔数，unknownMarketGroups 是无法归因"
                               "市场的分组数，不猜）",
                "schedule": "调度心跳与数据源健康没有市场口径，原样保留",
            }}
        return JSONResponse(status_code=200, content=content)

    # ── V3 → MCP 桥（平台 MCP 单一交互面）──────────────────────────────────────
    # 到这里为止 /api/v3/* 的路由已经全部登记完（子模块 + 上面的 overview），因此可以按
    # **路由表本身**造工具：每条路由一件 MCP 工具，调用体直接 await 同一条路由的 endpoint
    # 函数（同一个函数对象 → 同一份限流/缓存/信封，不存在第二份业务逻辑）。
    # 注册在 ``streamable_http_app()`` 之后也成立：SDK 的 tools/list 与 tools/call 都从
    # 同一个 ToolManager 现读，工具集在进程存活期内只增不减。
    #
    # 表面模式（规格 FR-TOOLS-003 / §10 决策 3）：
    #   * ``direct``    —— 上面这些注册原样保留：77 + 39 = 116 件全量直暴露（老行为）；
    #   * ``discovery`` —— 注册面只留 4 件高频直连 + ``list_tools`` / ``call_tool`` 两个发现入口；
    #     被省下的是 **schema 成本**，不是能力（代理转发的还是注册表里这些对象，
    #     见 platform/server/mcp_discovery.py 与 platform/tests/test_mcp_discovery.py）。
    v3_bridge, v3_tool_names = v3_mcp.register(app.state.mcp, app)
    app.state.v3_mcp_bridge = v3_bridge
    app.state.v3_mcp_tools = v3_tool_names
    app.state.mcp_surface = surface
    app.state.mcp_discovery = None
    # 只读面 /mcp/ro 的判据快照：注册表 annotations（现读 ToolManager）。**必须在 discovery
    # 的 register() 之前取**——那一步会把内层工具移出 /mcp 注册面，标注就再也读不到了。
    ro_annotations = mcp_discovery.registry_annotations(app.state.mcp)
    if surface == mcp_discovery.DISCOVERY:
        # 在同一个 MCPServer 上**注册**两个代理入口 + 4 件直连保留；既有注册表（`TOOLS` /
        # `V3Bridge.definitions`）一件不删——它们是代理的目录来源与转发目标。
        app.state.mcp_discovery = mcp_discovery.register(app.state.mcp, bound_tools, v3_bridge)

    # /mcp/ro：只读面（2026-09-21 漏洞修复，见 mcp_discovery 模块 docstring「只读面」）。
    # 缺省 discovery 面下写/交易工具的唯一到达路径是 call_tool 转发，而 Harness 白名单钩子
    # 按工具名匹配、看不到被转发的内层名字（真机后果：误领值班任务）。这里挂第二个 MCP
    # 端点：**同一实现、同一目录**（直连保留件复用同一个函数对象与同一份标注），仅两点不同：
    #   * 表面强制 discovery 形态（6 件），与 /mcp 的模式开关无关；
    #   * call_tool 转发前过注册表 annotations 闸门（readOnlyHint=true + 直连保留件才放行），
    #     写类一律 mcp/denied-by-policy，先于实参校验与 handler。
    mcp_ro_server = MCPServer(name=f"{mcp_tools.SERVER_NAME}-ro",
                              version=mcp_tools.SERVER_VERSION)
    mcp_ro_app = mcp_ro_server.streamable_http_app(streamable_http_path=mcp_discovery.READONLY_SURFACE_PATH,
                                                   json_response=True)
    app.state.mcp_ro = mcp_ro_server
    app.state.mcp_ro_app = mcp_ro_app
    app.state.mcp_ro_discovery = mcp_discovery.register_readonly(
        mcp_ro_server, bound_tools, v3_bridge, ro_annotations)

    # /mcp/chat：Pi Agent 对话面。同一实现、同一目录；call_tool 放行工作台全部只读数据
    # （含此前 /mcp/ro 因无 annotations 拒绝的基础只读件，以及 v3_credentials 状态）
    # 与用户确认的本地模拟盘操作。/mcp/ro 继续给研究 profile 做只读闸门。
    mcp_chat_server = MCPServer(name=f"{mcp_tools.SERVER_NAME}-chat",
                                version=mcp_tools.SERVER_VERSION)
    mcp_chat_app = mcp_chat_server.streamable_http_app(
        streamable_http_path=mcp_discovery.CHAT_SURFACE_PATH, json_response=True)
    app.state.mcp_chat = mcp_chat_server
    app.state.mcp_chat_app = mcp_chat_app
    app.state.mcp_chat_discovery = mcp_discovery.register_chat(
        mcp_chat_server, bound_tools, v3_bridge, ro_annotations)

    # /mcp：MCP streamable-http 端点（规格 §3.6，SDK 挂载）。
    # 有意差异 10：不用 ``app.mount("/mcp", mcp_app)``——Starlette 的 Mount 只匹配
    # ``/mcp/...``，裸 ``/mcp`` 会由 redirect_slashes 变成 307 跳转；MCP 客户端（含
    # dsh-mcp-client）对 307 的跟随策略不由我们掌握，且每次会话都多一跳。这里把 SDK 的
    # 路由**原样插进主 app 的 router**（路径仍是 ``/mcp``），位置固定在静态兜底之前，
    # 语义与挂载等价且没有跳转。token 中间件的判定路径 ``/mcp`` 与 ``/mcp/`` 前缀因此仍然
    # 精确命中（见 guard 的「等值或前缀」说明）。/mcp/ro 同一手法：SDK 侧 Route 精确匹配
    # ``/mcp/ro``（不是 Mount），token 中间件的 ``/mcp/`` 前缀判定覆盖它；它是第二个传输
    # 端点，不是 ``/api/v3/*`` 路由，路由⇄工具双射的推导式不受影响。
    app.router.routes.extend(mcp_app.routes)
    app.router.routes.extend(mcp_ro_app.routes)
    app.router.routes.extend(mcp_chat_app.routes)

    @app.get("/{path:path}")
    async def static_files(path: str):
        """Node 原实现（已退役）：GET 走静态托管 + SPA 兜底。"""
        return await _serve_static(root, path)

    @app.api_route("/{path:path}", methods=list(NON_GET_METHODS))
    async def non_get_fallback():
        """Node 原实现（已退役）：静态路径的非 GET 一律 405「仅 GET」信封。"""
        return error_envelope("trading/method-not-allowed", "仅 GET", 405)

    return app


def _read_mode(home):
    """store_access.read_mode 的容错包装：healthz 不应因数据文件损坏而 500。"""
    try:
        return store_access.read_mode(home)
    except Exception:  # noqa: BLE001
        return "unknown"


read_mode = _read_mode


async def _serve_static(root, url_path):
    """静态托管的异步外壳：全部文件系统操作（stat/读取）在线程里做，不阻塞事件循环。"""
    return await asyncio.to_thread(_serve_static_sync, root, url_path)


def _serve_static_sync(root, url_path):
    """Node 原实现（已退役）的 serveStatic：解码 → 边界防护 → 文件/SPA 兜底 → MIME。

    有意差异 6：Node 原实现用 ``path.join(dist, relative)``，它对以 ``/``
    开头的第二段**不重置**（``join('/a','/b') === '/a/b'``），而 Python 的 ``os.path.join``
    会重置（``'/b'``）——因此这里显式 ``lstrip('/')`` 后再拼接，保持与移植源同一落点。

    有意差异 9：``Content-Type`` 走 ``headers=`` 而不是 ``media_type=``。Starlette 会对
    ``text/*`` 追加 ``; charset=utf-8``，而已退役 Node 原实现的表里只有 ``.html``
    带 charset（``.js`` 是裸 ``text/javascript``、``.css`` 是裸 ``text/css``）；未收录扩展名
    一律 ``application/octet-stream``，不做任何猜测。
    """
    try:
        relative = "index.html" if url_path in ("", "/") else _decode(f"/{url_path}")
    except ValueError:
        return error_envelope("trading/invalid-operation", "路径编码非法", 400)
    target = os.path.normpath(os.path.join(str(root), relative.lstrip("/")))
    if target != str(root) and not target.startswith(str(root) + os.sep):
        # Node 原实现（已退役）：归一化后越出 root 一律 403（不泄漏目标路径）
        return error_envelope("trading/forbidden", "路径非法", 403)
    if not os.path.isfile(target):
        # SPA 路由兜底；index.html 也不存在 → 前端未构建
        index = os.path.join(str(root), "index.html")
        if url_path not in ("", "/") and os.path.isfile(index):
            target = index
        else:
            return error_envelope("trading/not-found",
                                  "前端未构建（npm --prefix platform/web-pro run build）", 404)
    try:
        content = Path(target).read_bytes()
    except OSError as error:
        # Node 原实现（已退役）：读取失败 → 500 trading/internal
        return error_envelope("trading/internal", f"静态文件读取失败：{error}"[:300], 500)
    media_type = MIME.get(os.path.splitext(target)[1]) or "application/octet-stream"
    return Response(content=content, headers={"Content-Type": media_type})


_BAD_ESCAPE = re.compile(r"%(?![0-9A-Fa-f]{2})")


def _decode(value):
    """``decodeURIComponent`` 等价：%XX 必须成对；解码失败/含 NUL 抛 ValueError。

    ``urllib.parse.unquote`` 默认会吞掉非法转义（``errors="replace"`` 语义），而
    ``decodeURIComponent`` 抛 URIError——这里先自己判非法转义，再解码（Node 原实现已退役的
    try/catch 落到 400）。
    """
    if _BAD_ESCAPE.search(value):
        raise ValueError(f"invalid escape in {value!r}")
    decoded = unquote(value, errors="strict")
    if "\x00" in decoded:
        raise ValueError("NUL in path")
    return decoded
