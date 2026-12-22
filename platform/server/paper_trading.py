"""完全本地化的多市场模拟撮合与账本引擎（SQLite 持久化，唯一交易事实源）。

设计目标：
  * **100,000 CNY 统一共享资金池**：港股（HK / HKD）、美股（US / USD）、A 股（SH/SZ/BJ / CNY）
    共享同一笔初始本金（默认 100,000.00 CNY，可配置、可一键重置）。
  * **真实多币种汇率换算**：支持在线获取实时汇率（带 TTL 缓存）并在断网/受限时显式降级为
    静态参考汇率；任何汇率输出都诚实标注 ``rate`` / ``source`` / ``as_of`` / ``is_fallback``。
  * **完整市场交易规则与成本模拟**：
      - A 股（SH/SZ/BJ）：100 股最小买入单位、**T+1 卖出限制**（当日买入次日可卖）、
        佣金 0.025%（最低 5 CNY）+ 过户费 0.001% + 卖出印花税 0.05%；
      - 港股（HK）：按标的手数（常见蓝筹内置手数表，缺省 100 股）、T+0、
        佣金 0.03%（最低 3 HKD）+ 平台费 15 HKD + 双向印花税 0.10% + 监管征费 0.0085%；
      - 美股（US）：1 股起买、T+0、
        佣金 $0.0049/股（最低 $0.99）+ 平台费 $0.005/股（最低 $1.00）+ 卖出 SEC/TAF 费；
      - 滑点模拟：默认 5 bps（0.05%，可配置），买单上滑、卖单下滑。
  * **持久化与重启恢复**：全部账户、资金流水、持仓、委托、成交、自动交易审计日志与每日权益
    快照落盘至 ``<home>/paper_trading.db``（可用环境变量 ``QUANT_PAPER_DB`` 覆盖），
    采用 WAL + ``busy_timeout`` + ``BEGIN IMMEDIATE`` 短事务，服务重启后状态完整保留。
  * **零富途下单依赖**：本引擎完全在本地完成撮合与记账，富途仅保留为只读行情数据源。
"""
from __future__ import annotations

import copy
import json
import math
import os
import sqlite3
import threading
import time
import urllib.error
import urllib.request
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

__all__ = [
    "DB_ENV",
    "DB_FILENAME",
    "DEFAULT_CONFIG",
    "DEFAULT_INITIAL_CAPITAL",
    "FALLBACK_FX_TO_CNY",
    "HK_LOT_SIZES",
    "MARKET_CURRENCY",
    "PaperOrderError",
    "PaperTradingEngine",
    "SUPPORTED_MARKETS",
    "calc_fees",
    "get_engine",
    "get_fx_rates",
    "lot_size_for",
    "market_chain",
    "market_of_symbol",
    "normalize_symbol",
    "paper_db_path",
]

DB_FILENAME = "paper_trading.db"
DB_ENV = "QUANT_PAPER_DB"
DEFAULT_BASE_CURRENCY = "CNY"
DEFAULT_INITIAL_CAPITAL = 100_000.0

SUPPORTED_MARKETS = ("SH", "SZ", "BJ", "HK", "US")
MARKET_CURRENCY = {
    "SH": "CNY",
    "SZ": "CNY",
    "BJ": "CNY",
    "HK": "HKD",
    "US": "USD",
}
MARKET_CHAIN = {
    "SH": "SH",
    "SZ": "SH",
    "BJ": "SH",
    "HK": "HK",
    "US": "US",
}
CHAIN_ACCOUNT_IDS = {
    "SH": "LOCAL-PAPER-SH",
    "HK": "LOCAL-PAPER-HK",
    "US": "LOCAL-PAPER-US",
}
CHAIN_MARKET_IDS = {"HK": 1, "SH": 3, "US": 100}

#: 常见港股蓝筹每手股数（未列出的港股默认 100 股，避免盲猜 0 或报错）
HK_LOT_SIZES = {
    "HK.00700": 100,   # 腾讯控股
    "HK.09988": 100,   # 阿里巴巴-W
    "HK.03690": 100,   # 美团-W
    "HK.09618": 50,    # 京东集团-SW
    "HK.09888": 50,    # 百度集团-SW
    "HK.01810": 200,   # 小米集团-W
    "HK.00005": 400,   # 汇丰控股
    "HK.00941": 500,   # 中国移动
    "HK.01211": 500,   # 比亚迪股份
    "HK.00388": 100,   # 香港交易所
    "HK.02318": 500,   # 中国平安
    "HK.00981": 500,   # 中芯国际
    "HK.02015": 100,   # 理想汽车-W
    "HK.09866": 10,    # 蔚来-SW
    "HK.09868": 100,   # 小鹏汽车-W
}

#: 静态兜底汇率（仅当在线汇率不可达时使用，且响应会明确标 ``is_fallback: true``）
FALLBACK_FX_TO_CNY = {
    "CNY": 1.0,
    "USD": 7.25,
    "HKD": 0.93,
}

#: 默认本地模拟交易与自动执行参数（默认开启自动交易）
DEFAULT_CONFIG = {
    "auto_trade_enabled": True,
    "initial_capital": DEFAULT_INITIAL_CAPITAL,
    "base_currency": DEFAULT_BASE_CURRENCY,
    "slippage_bps": 5.0,
    "max_order_pct": 20.0,
    "max_position_pct": 25.0,
    "max_total_exposure_pct": 95.0,
    "min_cash_reserve_pct": 5.0,
    "default_order_pct": 12.0,
    "cooldown_minutes": 0,
    "allow_markets": ["SH", "HK", "US"],
}

_TZ8 = timezone(timedelta(hours=8))
_FX_LOCK = threading.Lock()
_FX_CACHE: dict[str, Any] = {"fetched_at": 0.0, "rates": None}
_FX_TTL_SECONDS = 900.0
_ENGINE_LOCK = threading.Lock()
_ENGINES: dict[str, "PaperTradingEngine"] = {}


class PaperOrderError(ValueError):
    """本地模拟盘下单/风控/规则校验失败（带结构化错误码，不抛 500）。"""

    def __init__(self, code: str, message: str, **details: Any):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _today_bj() -> str:
    return datetime.now(_TZ8).strftime("%Y-%m-%d")


def _round2(value: float) -> float:
    return round(float(value), 2)


def _round4(value: float) -> float:
    return round(float(value), 4)


def paper_db_path(home: str | Path | None = None) -> Path:
    """解析本地模拟交易数据库路径：``$QUANT_PAPER_DB`` → ``<home>/paper_trading.db``。"""
    override = os.environ.get(DB_ENV)
    if override:
        p = Path(override).expanduser()
        if not p.is_absolute() and home:
            p = Path(home).expanduser() / p
        return p
    base = Path(home).expanduser() if home else Path(os.environ.get("DSH_HOME") or Path.home() / ".dsh").expanduser()
    return base / DB_FILENAME


def normalize_symbol(raw: str) -> str:
    """归一化标的代码到 ``MARKET.CODE``（支持 ``SH.600519`` / ``600519`` / ``HK.00700`` / ``US.AAPL``）。"""
    text = str(raw or "").strip().upper()
    if not text:
        raise PaperOrderError("paper/invalid-symbol", "标的代码不能为空")
    if "." in text:
        prefix, code = text.split(".", 1)
        prefix = prefix.strip().upper()
        code = code.strip().upper()
        if prefix not in SUPPORTED_MARKETS or not code:
            raise PaperOrderError(
                "paper/invalid-symbol",
                f"不支持的标的前缀 {prefix!r}，仅支持 SH/SZ/BJ/HK/US（例如 SH.600519 / HK.00700 / US.AAPL）",
            )
        if prefix == "HK" and code.isdigit() and len(code) < 5:
            code = code.zfill(5)
        return f"{prefix}.{code}"
    # 无前缀的常见写法推断
    if text.isdigit():
        if len(text) == 6:
            if text.startswith(("6", "9")):
                return f"SH.{text}"
            if text.startswith(("0", "3", "2")):
                return f"SZ.{text}"
            if text.startswith(("4", "8")):
                return f"BJ.{text}"
        if len(text) <= 5:
            return f"HK.{text.zfill(5)}"
    if text.isalpha() and 1 <= len(text) <= 6:
        return f"US.{text}"
    raise PaperOrderError(
        "paper/invalid-symbol",
        f"无法识别标的代码 {raw!r}，请使用 SH./SZ./HK./US. 前缀",
    )


def market_of_symbol(symbol: str) -> str:
    norm = normalize_symbol(symbol)
    return norm.split(".", 1)[0]


def market_chain(market: str) -> str:
    m = str(market or "").strip().upper()
    return MARKET_CHAIN.get(m, m)


def currency_of_market(market: str) -> str:
    m = str(market or "").strip().upper()
    return MARKET_CURRENCY.get(m, "CNY")


def lot_size_for(symbol: str) -> int:
    norm = normalize_symbol(symbol)
    mkt = norm.split(".", 1)[0]
    if mkt in ("SH", "SZ", "BJ"):
        return 100
    if mkt == "HK":
        return HK_LOT_SIZES.get(norm, 100)
    return 1


def calc_fees(market: str, side: str, qty: int, price_local: float) -> dict[str, float]:
    """按市场规则计算本地币种交易费用（佣金 / 平台费 / 印花税与监管费）。"""
    mkt = str(market).upper()
    notional = abs(float(qty) * float(price_local))
    is_sell = str(side).upper() == "SELL"
    commission = 0.0
    platform_fee = 0.0
    stamp_duty = 0.0
    other_fee = 0.0

    if mkt in ("SH", "SZ", "BJ"):
        commission = max(5.0, notional * 0.00025)
        other_fee = notional * 0.00001  # 过户费
        stamp_duty = notional * 0.0005 if is_sell else 0.0
    elif mkt == "HK":
        commission = max(3.0, notional * 0.0003)
        platform_fee = 15.0
        stamp_duty = math.ceil(notional * 0.001) if notional > 0 else 0.0
        other_fee = notional * 0.000085  # SFC + HKEX + FRC 征费
    elif mkt == "US":
        commission = max(0.99, qty * 0.0049)
        platform_fee = max(1.00, qty * 0.005)
        other_fee = max(0.01, notional * 0.0000278) if is_sell else 0.0
    else:
        commission = max(1.0, notional * 0.0005)

    total = _round4(commission + platform_fee + stamp_duty + other_fee)
    return {
        "commission_local": _round4(commission + platform_fee),
        "platform_fee_local": _round4(platform_fee),
        "stamp_duty_local": _round4(stamp_duty),
        "other_fee_local": _round4(other_fee),
        "total_fee_local": total,
    }


def _fetch_live_fx_to_cny(timeout: float = 3.0) -> dict[str, dict[str, Any]] | None:
    """尝试从免密钥公开外汇接口获取 USD/HKD → CNY 汇率；失败返回 None。"""
    now_iso = _utc_now()
    # 1) open.er-api.com（免费免密钥，以 CNY 为基准反算）
    for url, source_label in (
        ("https://open.er-api.com/v6/latest/CNY", "open.er-api.com"),
        ("https://api.frankfurter.app/latest?from=CNY&to=USD,HKD", "frankfurter.app"),
    ):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "dsh-local-paper/1.0"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            rates = data.get("rates") if isinstance(data, dict) else None
            if not isinstance(rates, dict):
                continue
            cny_per_usd = (1.0 / float(rates["USD"])) if rates.get("USD") else None
            cny_per_hkd = (1.0 / float(rates["HKD"])) if rates.get("HKD") else None
            if cny_per_usd and cny_per_hkd and 4.0 < cny_per_usd < 12.0 and 0.5 < cny_per_hkd < 2.0:
                return {
                    "CNY": {"rate": 1.0, "source": "identity", "as_of": now_iso, "is_fallback": False},
                    "USD": {"rate": _round4(cny_per_usd), "source": source_label, "as_of": now_iso, "is_fallback": False},
                    "HKD": {"rate": _round4(cny_per_hkd), "source": source_label, "as_of": now_iso, "is_fallback": False},
                }
        except Exception:  # noqa: BLE001
            continue
    return None


def get_fx_rates(*, force_refresh: bool = False, allow_network: bool = True) -> dict[str, dict[str, Any]]:
    """返回 ``{CNY, USD, HKD} -> {rate, source, as_of, is_fallback}``（相对 CNY 的折算汇率）。"""
    now_ts = time.time()
    with _FX_LOCK:
        cached = _FX_CACHE.get("rates")
        if not force_refresh and cached is not None and (now_ts - float(_FX_CACHE["fetched_at"])) < _FX_TTL_SECONDS:
            return copy.deepcopy(cached)

    live = None
    if allow_network and os.environ.get("QUANT_PAPER_FX_OFFLINE", "").strip().lower() not in ("1", "true", "yes"):
        live = _fetch_live_fx_to_cny()

    if live is None:
        now_iso = _utc_now()
        live = {
            "CNY": {"rate": 1.0, "source": "identity", "as_of": now_iso, "is_fallback": False},
            "USD": {"rate": FALLBACK_FX_TO_CNY["USD"], "source": "fallback/static-reference", "as_of": now_iso, "is_fallback": True},
            "HKD": {"rate": FALLBACK_FX_TO_CNY["HKD"], "source": "fallback/static-reference", "as_of": now_iso, "is_fallback": True},
        }

    with _FX_LOCK:
        _FX_CACHE["rates"] = copy.deepcopy(live)
        _FX_CACHE["fetched_at"] = now_ts
    return live


_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS paper_account (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    base_currency TEXT NOT NULL DEFAULT 'CNY',
    initial_capital REAL NOT NULL DEFAULT 100000.0,
    cash_base REAL NOT NULL DEFAULT 100000.0,
    realized_pnl_base REAL NOT NULL DEFAULT 0.0,
    total_fees_base REAL NOT NULL DEFAULT 0.0,
    auto_trade_enabled INTEGER NOT NULL DEFAULT 1,
    config_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS paper_positions (
    symbol TEXT PRIMARY KEY,
    market TEXT NOT NULL,
    currency TEXT NOT NULL,
    qty INTEGER NOT NULL DEFAULT 0,
    avg_cost_local REAL NOT NULL DEFAULT 0.0,
    avg_cost_base REAL NOT NULL DEFAULT 0.0,
    bought_today_qty INTEGER NOT NULL DEFAULT 0,
    last_buy_date TEXT,
    last_mark_local REAL,
    last_mark_as_of TEXT,
    realized_pnl_base REAL NOT NULL DEFAULT 0.0,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS paper_orders (
    order_id TEXT PRIMARY KEY,
    client_order_id TEXT UNIQUE,
    symbol TEXT NOT NULL,
    market TEXT NOT NULL,
    currency TEXT NOT NULL,
    side TEXT NOT NULL,
    order_type TEXT NOT NULL,
    qty INTEGER NOT NULL,
    limit_price REAL,
    fill_price REAL,
    filled_qty INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL,
    fx_rate REAL NOT NULL DEFAULT 1.0,
    fx_source TEXT,
    fx_as_of TEXT,
    notional_local REAL NOT NULL DEFAULT 0.0,
    notional_base REAL NOT NULL DEFAULT 0.0,
    fee_local REAL NOT NULL DEFAULT 0.0,
    fee_base REAL NOT NULL DEFAULT 0.0,
    slippage_bps REAL NOT NULL DEFAULT 0.0,
    source_kind TEXT NOT NULL DEFAULT 'manual',
    opportunity_id TEXT,
    idempotency_key TEXT,
    reason TEXT,
    reject_reason TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_paper_orders_market ON paper_orders(market, created_at);
CREATE INDEX IF NOT EXISTS idx_paper_orders_status ON paper_orders(status, created_at);

CREATE TABLE IF NOT EXISTS paper_fills (
    fill_id TEXT PRIMARY KEY,
    order_id TEXT NOT NULL,
    symbol TEXT NOT NULL,
    market TEXT NOT NULL,
    currency TEXT NOT NULL,
    side TEXT NOT NULL,
    qty INTEGER NOT NULL,
    price_local REAL NOT NULL,
    fx_rate REAL NOT NULL DEFAULT 1.0,
    fx_source TEXT,
    fx_as_of TEXT,
    gross_local REAL NOT NULL,
    gross_base REAL NOT NULL,
    fee_local REAL NOT NULL,
    fee_base REAL NOT NULL,
    commission_local REAL NOT NULL DEFAULT 0.0,
    stamp_duty_local REAL NOT NULL DEFAULT 0.0,
    realized_pnl_base REAL NOT NULL DEFAULT 0.0,
    source_kind TEXT NOT NULL DEFAULT 'manual',
    opportunity_id TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_paper_fills_market ON paper_fills(market, created_at);

CREATE TABLE IF NOT EXISTS paper_cash_ledger (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_type TEXT NOT NULL,
    amount_base REAL NOT NULL,
    balance_after_base REAL NOT NULL,
    order_id TEXT,
    symbol TEXT,
    market TEXT,
    currency TEXT,
    fx_rate REAL,
    note TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS paper_auto_executions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    idempotency_key TEXT UNIQUE NOT NULL,
    opportunity_id TEXT,
    source_kind TEXT NOT NULL,
    symbol TEXT NOT NULL,
    market TEXT NOT NULL,
    action TEXT NOT NULL,
    status TEXT NOT NULL,
    order_id TEXT,
    qty INTEGER NOT NULL DEFAULT 0,
    price_local REAL,
    notional_base REAL NOT NULL DEFAULT 0.0,
    reason TEXT,
    detail_json TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_paper_auto_created ON paper_auto_executions(created_at);

CREATE TABLE IF NOT EXISTS paper_equity_marks (
    date TEXT PRIMARY KEY,
    total_equity_base REAL NOT NULL,
    cash_base REAL NOT NULL,
    market_value_base REAL NOT NULL,
    unrealized_pnl_base REAL NOT NULL,
    realized_pnl_base REAL NOT NULL,
    updated_at TEXT NOT NULL
);
"""


def _merge_config(raw: dict[str, Any] | None) -> dict[str, Any]:
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    if isinstance(raw, dict):
        for k, v in raw.items():
            if k in cfg and v is not None:
                cfg[k] = v
    return cfg


class PaperTradingEngine:
    """SQLite 持久化的本地多市场模拟撮合与账本引擎（10 万 CNY 跨市场共享资金池）。"""

    def __init__(
        self,
        home: str | Path | None = None,
        *,
        db_file: str | Path | None = None,
        fx_provider: Callable[[], dict[str, dict[str, Any]]] | None = None,
        today_fn: Callable[[], str] | None = None,
    ):
        self.home = str(home) if home is not None else str(
            Path(os.environ.get("DSH_HOME") or Path.home() / ".dsh").expanduser()
        )
        self.db_file = Path(db_file).expanduser() if db_file is not None else paper_db_path(self.home)
        self._fx_provider = fx_provider
        self._today_fn = today_fn or _today_bj
        self._lock = threading.RLock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        self.db_file.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_file), timeout=10.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _init_db(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.executescript(_SCHEMA_SQL)
                row = conn.execute("SELECT id FROM paper_account WHERE id = 1").fetchone()
                if row is None:
                    now = _utc_now()
                    cfg_json = json.dumps(DEFAULT_CONFIG, ensure_ascii=False)
                    conn.execute("BEGIN IMMEDIATE")
                    conn.execute(
                        """INSERT INTO paper_account
                           (id, base_currency, initial_capital, cash_base, realized_pnl_base,
                            total_fees_base, auto_trade_enabled, config_json, created_at, updated_at)
                           VALUES (1, ?, ?, ?, 0.0, 0.0, 1, ?, ?, ?)""",
                        (DEFAULT_BASE_CURRENCY, DEFAULT_INITIAL_CAPITAL, DEFAULT_INITIAL_CAPITAL, cfg_json, now, now),
                    )
                    conn.execute(
                        """INSERT INTO paper_cash_ledger
                           (event_type, amount_base, balance_after_base, currency, fx_rate, note, created_at)
                           VALUES ('INIT', ?, ?, ?, 1.0, ?, ?)""",
                        (
                            DEFAULT_INITIAL_CAPITAL,
                            DEFAULT_INITIAL_CAPITAL,
                            DEFAULT_BASE_CURRENCY,
                            "初始化本地模拟账户（港股/美股/A股共享 100,000 CNY 初始资金）",
                            now,
                        ),
                    )
                    conn.execute(
                        """INSERT OR REPLACE INTO paper_equity_marks
                           (date, total_equity_base, cash_base, market_value_base,
                            unrealized_pnl_base, realized_pnl_base, updated_at)
                           VALUES (?, ?, ?, 0.0, 0.0, 0.0, ?)""",
                        (self._today_fn(), DEFAULT_INITIAL_CAPITAL, DEFAULT_INITIAL_CAPITAL, now),
                    )
                    conn.execute("COMMIT")
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            finally:
                conn.close()

    def fx_rates(self, *, force_refresh: bool = False) -> dict[str, dict[str, Any]]:
        if self._fx_provider is not None:
            return copy.deepcopy(self._fx_provider())
        return get_fx_rates(force_refresh=force_refresh)

    def _read_account_row(self, conn: sqlite3.Connection) -> dict[str, Any]:
        row = conn.execute("SELECT * FROM paper_account WHERE id = 1").fetchone()
        if row is None:
            self._init_db()
            row = conn.execute("SELECT * FROM paper_account WHERE id = 1").fetchone()
        d = dict(row)
        try:
            raw_cfg = json.loads(d.get("config_json") or "{}")
        except ValueError:
            raw_cfg = {}
        cfg = _merge_config(raw_cfg)
        cfg["auto_trade_enabled"] = bool(d.get("auto_trade_enabled", 1))
        cfg["initial_capital"] = float(d.get("initial_capital", DEFAULT_INITIAL_CAPITAL))
        cfg["base_currency"] = str(d.get("base_currency") or DEFAULT_BASE_CURRENCY)
        d["config"] = cfg
        return d

    def _sellable_qty(self, pos: dict[str, Any], today: str) -> int:
        qty = int(pos.get("qty") or 0)
        if qty <= 0:
            return 0
        mkt = str(pos.get("market") or "").upper()
        if mkt in ("SH", "SZ", "BJ") and pos.get("last_buy_date") == today:
            locked = int(pos.get("bought_today_qty") or 0)
            return max(0, qty - locked)
        return qty

    # ------------------------------------------------------------------
    # 配置与重置
    # ------------------------------------------------------------------
    def get_config(self) -> dict[str, Any]:
        with self._lock:
            conn = self._connect()
            try:
                acct = self._read_account_row(conn)
                return acct["config"]
            finally:
                conn.close()

    def update_config(self, updates: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(updates, dict):
            raise PaperOrderError("paper/invalid-config", "配置载荷需为 JSON 对象")
        with self._lock:
            conn = self._connect()
            try:
                acct = self._read_account_row(conn)
                cfg = dict(acct["config"])
                if "auto_trade_enabled" in updates:
                    if not isinstance(updates["auto_trade_enabled"], bool):
                        raise PaperOrderError("paper/invalid-config", "auto_trade_enabled 必须为布尔值")
                    cfg["auto_trade_enabled"] = updates["auto_trade_enabled"]
                for key, lo, hi in (
                    ("slippage_bps", 0.0, 200.0),
                    ("max_order_pct", 1.0, 100.0),
                    ("max_position_pct", 1.0, 100.0),
                    ("max_total_exposure_pct", 5.0, 100.0),
                    ("min_cash_reserve_pct", 0.0, 90.0),
                    ("default_order_pct", 1.0, 50.0),
                    ("cooldown_minutes", 0.0, 1440.0),
                ):
                    if key in updates and updates[key] is not None:
                        val = float(updates[key])
                        if not math.isfinite(val) or val < lo or val > hi:
                            raise PaperOrderError("paper/invalid-config", f"{key} 需在 [{lo}, {hi}] 区间内")
                        cfg[key] = int(val) if key == "cooldown_minutes" else round(val, 4)
                if "allow_markets" in updates and updates["allow_markets"] is not None:
                    raw_mkts = updates["allow_markets"]
                    if not isinstance(raw_mkts, list):
                        raise PaperOrderError("paper/invalid-config", "allow_markets 需为市场代码列表（SH/HK/US）")
                    norm_mkts = []
                    for m in raw_mkts:
                        cm = market_chain(str(m))
                        if cm not in ("SH", "HK", "US"):
                            raise PaperOrderError("paper/invalid-config", f"不支持的市场 {m!r}（仅支持 SH/HK/US）")
                        if cm not in norm_mkts:
                            norm_mkts.append(cm)
                    cfg["allow_markets"] = norm_mkts

                now = _utc_now()
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    """UPDATE paper_account
                       SET auto_trade_enabled = ?, config_json = ?, updated_at = ?
                       WHERE id = 1""",
                    (1 if cfg["auto_trade_enabled"] else 0, json.dumps(cfg, ensure_ascii=False), now),
                )
                conn.execute("COMMIT")
                return cfg
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            finally:
                conn.close()

    def reset_account(
        self,
        *,
        initial_capital: float | None = None,
        auto_trade_enabled: bool | None = None,
        clear_auto_log: bool = True,
    ) -> dict[str, Any]:
        """重置本地模拟账户至初始本金（默认 100,000 CNY），清空持仓/委托/成交。"""
        with self._lock:
            conn = self._connect()
            try:
                acct = self._read_account_row(conn)
                cfg = dict(acct["config"])
                cap = float(initial_capital) if initial_capital is not None else float(
                    cfg.get("initial_capital") or DEFAULT_INITIAL_CAPITAL
                )
                if not math.isfinite(cap) or cap < 1000.0 or cap > 100_000_000.0:
                    raise PaperOrderError("paper/invalid-capital", "initial_capital 需在 1,000 至 100,000,000 CNY 之间")
                if auto_trade_enabled is not None:
                    cfg["auto_trade_enabled"] = bool(auto_trade_enabled)
                cfg["initial_capital"] = _round2(cap)
                now = _utc_now()

                conn.execute("BEGIN IMMEDIATE")
                conn.execute("DELETE FROM paper_positions")
                conn.execute("DELETE FROM paper_orders")
                conn.execute("DELETE FROM paper_fills")
                conn.execute("DELETE FROM paper_cash_ledger")
                conn.execute("DELETE FROM paper_equity_marks")
                if clear_auto_log:
                    conn.execute("DELETE FROM paper_auto_executions")
                conn.execute(
                    """UPDATE paper_account
                       SET base_currency = ?, initial_capital = ?, cash_base = ?,
                           realized_pnl_base = 0.0, total_fees_base = 0.0,
                           auto_trade_enabled = ?, config_json = ?, updated_at = ?
                       WHERE id = 1""",
                    (
                        DEFAULT_BASE_CURRENCY,
                        _round2(cap),
                        _round2(cap),
                        1 if cfg["auto_trade_enabled"] else 0,
                        json.dumps(cfg, ensure_ascii=False),
                        now,
                    ),
                )
                conn.execute(
                    """INSERT INTO paper_cash_ledger
                       (event_type, amount_base, balance_after_base, currency, fx_rate, note, created_at)
                       VALUES ('RESET', ?, ?, ?, 1.0, ?, ?)""",
                    (
                        _round2(cap),
                        _round2(cap),
                        DEFAULT_BASE_CURRENCY,
                        f"重置本地模拟账户初始资金为 {_round2(cap):,.2f} CNY（港/美/A 股共享）",
                        now,
                    ),
                )
                conn.execute(
                    """INSERT OR REPLACE INTO paper_equity_marks
                       (date, total_equity_base, cash_base, market_value_base,
                        unrealized_pnl_base, realized_pnl_base, updated_at)
                       VALUES (?, ?, ?, 0.0, 0.0, 0.0, ?)""",
                    (self._today_fn(), _round2(cap), _round2(cap), now),
                )
                conn.execute("COMMIT")
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            finally:
                conn.close()
        return self.account_summary()

    # ------------------------------------------------------------------
    # 下单 / 撮合 / 撤单 / 改单 / 盯市
    # ------------------------------------------------------------------
    def place_order(
        self,
        *,
        symbol: str,
        side: str,
        qty: int,
        price: float | None = None,
        order_type: str = "MARKET",
        market_price: float | None = None,
        client_order_id: str | None = None,
        source_kind: str = "manual",
        opportunity_id: str | None = None,
        idempotency_key: str | None = None,
        reason: str | None = None,
    ) -> dict[str, Any]:
        """在本地 SQLite 模拟盘下单并按市场规则撮合。

        * ``MARKET`` 单：立即按 ``ref_price`` ± 滑点成交；
        * ``LIMIT`` 单：若限价可立即成交（买单限价 ≥ 现价或卖单限价 ≤ 现价）则即时成交，
          否则作为挂单（``status='submitted'``）保留，可后续撤单或行情触达后撮合。
        """
        norm_symbol = normalize_symbol(symbol)
        mkt = norm_symbol.split(".", 1)[0]
        currency = currency_of_market(mkt)
        side_u = str(side or "").strip().upper()
        if side_u not in ("BUY", "SELL"):
            raise PaperOrderError("paper/invalid-side", f"方向非法：{side!r}（仅支持 BUY / SELL）")
        otype = str(order_type or "MARKET").strip().upper()
        if otype not in ("MARKET", "LIMIT"):
            raise PaperOrderError("paper/invalid-order-type", f"委托类型非法：{order_type!r}（本地模拟支持 MARKET / LIMIT）")
        if isinstance(qty, bool) or not isinstance(qty, int) or qty <= 0:
            raise PaperOrderError("paper/invalid-qty", f"委托数量必须为正整数，收到 {qty!r}")

        ref_price = market_price if market_price is not None else price
        limit_price = float(price) if (otype == "LIMIT" and price is not None) else None
        if otype == "LIMIT" and (limit_price is None or not math.isfinite(limit_price) or limit_price <= 0):
            raise PaperOrderError("paper/invalid-price", "LIMIT 限价单必须提供正数 price")
        if ref_price is None or not math.isfinite(float(ref_price)) or float(ref_price) <= 0:
            raise PaperOrderError("paper/missing-price", f"{norm_symbol} 缺少有效参考成交价（price / market_price）")
        ref_price_f = float(ref_price)

        fx_map = self.fx_rates()
        fx_info = fx_map.get(currency) or {"rate": FALLBACK_FX_TO_CNY.get(currency, 1.0), "source": "fallback/static-reference", "as_of": _utc_now(), "is_fallback": True}
        fx_rate = float(fx_info["rate"])
        fx_source = str(fx_info["source"])
        fx_as_of = str(fx_info["as_of"])
        today = self._today_fn()
        lot = lot_size_for(norm_symbol)

        with self._lock:
            conn = self._connect()
            try:
                # 幂等查重：client_order_id 已存在则直接回放，不重复扣款
                if client_order_id:
                    existing = conn.execute(
                        "SELECT * FROM paper_orders WHERE client_order_id = ?",
                        (str(client_order_id),),
                    ).fetchone()
                    if existing is not None:
                        return {
                            "order": dict(existing),
                            "fill": None,
                            "replayed": True,
                            "account": self._summary_in_conn(conn, fx_map, today),
                        }

                acct = self._read_account_row(conn)
                cfg = acct["config"]
                slippage_bps = float(cfg.get("slippage_bps", 5.0))
                pos_row = conn.execute(
                    "SELECT * FROM paper_positions WHERE symbol = ?",
                    (norm_symbol,),
                ).fetchone()
                pos = dict(pos_row) if pos_row is not None else None
                if otype == "LIMIT" and market_price is None and pos is not None:
                    mark_ref = float(pos.get("last_mark_local") or 0.0)
                    if math.isfinite(mark_ref) and mark_ref > 0:
                        ref_price_f = mark_ref

                # 手数校验
                if side_u == "BUY":
                    if qty % lot != 0:
                        raise PaperOrderError(
                            "paper/invalid-lot",
                            f"{norm_symbol}（{mkt}）最小交易单位为 {lot} 股，买入数量 {qty} 不是整手",
                            lot_size=lot,
                            market=mkt,
                        )
                else:
                    if pos is None or int(pos["qty"]) <= 0:
                        raise PaperOrderError(
                            "paper/no-position",
                            f"{norm_symbol} 当前无持仓，无法卖出",
                            symbol=norm_symbol,
                        )
                    sellable = self._sellable_qty(pos, today)
                    if qty > sellable:
                        if mkt in ("SH", "SZ", "BJ") and qty <= int(pos["qty"]):
                            raise PaperOrderError(
                                "paper/t1-restricted",
                                f"{norm_symbol} 受 A 股 T+1 规则限制：持仓 {pos['qty']} 股，"
                                f"当日买入 {pos['bought_today_qty']} 股，今日可卖仅 {sellable} 股",
                                held_qty=int(pos["qty"]),
                                sellable_qty=sellable,
                                bought_today_qty=int(pos["bought_today_qty"]),
                            )
                        raise PaperOrderError(
                            "paper/insufficient-position",
                            f"{norm_symbol} 可卖数量不足：请求卖出 {qty} 股，当前可卖 {sellable} 股",
                            sellable_qty=sellable,
                        )
                    # A股/港股允许清仓碎股，否则按手数约束
                    if qty != sellable and qty % lot != 0:
                        raise PaperOrderError(
                            "paper/invalid-lot",
                            f"{norm_symbol}（{mkt}）卖出数量需为 {lot} 股整数倍（或全部清仓 {sellable} 股）",
                            lot_size=lot,
                            sellable_qty=sellable,
                        )

                # 判断是否可即时成交
                slip_mult = (1.0 + slippage_bps / 10_000.0) if side_u == "BUY" else (1.0 - slippage_bps / 10_000.0)
                if otype == "MARKET":
                    can_fill = True
                    exec_price = _round4(max(0.0001, ref_price_f * slip_mult))
                else:
                    assert limit_price is not None
                    if side_u == "BUY":
                        can_fill = limit_price >= ref_price_f
                        exec_price = _round4(min(limit_price, ref_price_f * slip_mult))
                    else:
                        can_fill = limit_price <= ref_price_f
                        exec_price = _round4(max(limit_price, ref_price_f * slip_mult))

                check_price = exec_price if can_fill else float(limit_price or ref_price_f)
                fees = calc_fees(mkt, side_u, qty, check_price)
                gross_local = _round4(qty * check_price)
                gross_base = _round2(gross_local * fx_rate)
                fee_local = float(fees["total_fee_local"])
                fee_base = _round2(fee_local * fx_rate)

                cash_base = float(acct["cash_base"])
                # 扣减所有在途买单冻结资金
                reserved_buy = self._reserved_buy_cash(conn)
                available_cash = max(0.0, cash_base - reserved_buy)
                if side_u == "BUY":
                    total_need_base = _round2(gross_base + fee_base)
                    if total_need_base > available_cash + 1e-6:
                        raise PaperOrderError(
                            "paper/insufficient-cash",
                            f"可用共享资金不足：需 {total_need_base:,.2f} CNY（含费用 {fee_base:,.2f} CNY，"
                            f"汇率 {currency}/CNY={fx_rate}），当前可用 {available_cash:,.2f} CNY",
                            required_base=total_need_base,
                            available_cash_base=_round2(available_cash),
                            currency=currency,
                            fx_rate=fx_rate,
                        )

                now = _utc_now()
                order_id = f"PORD-{uuid.uuid4().hex[:12].upper()}"
                cid = str(client_order_id) if client_order_id else f"CID-{uuid.uuid4().hex[:12].upper()}"

                conn.execute("BEGIN IMMEDIATE")
                fill_dict = None
                if can_fill:
                    realized_pnl_base = 0.0
                    new_cash_base = cash_base
                    if side_u == "BUY":
                        total_debit = _round2(gross_base + fee_base)
                        new_cash_base = _round2(cash_base - total_debit)
                        prev_qty = int(pos["qty"]) if pos else 0
                        prev_cost_local = float(pos["avg_cost_local"]) if pos else 0.0
                        prev_cost_base = float(pos["avg_cost_base"]) if pos else 0.0
                        prev_bought_today = (
                            int(pos["bought_today_qty"])
                            if (pos and pos.get("last_buy_date") == today)
                            else 0
                        )
                        new_qty = prev_qty + qty
                        new_avg_local = _round4((prev_qty * prev_cost_local + gross_local + fee_local) / new_qty)
                        new_avg_base = _round4((prev_qty * prev_cost_base + total_debit) / new_qty)
                        prev_realized = float(pos["realized_pnl_base"]) if pos else 0.0
                        conn.execute(
                            """INSERT INTO paper_positions
                               (symbol, market, currency, qty, avg_cost_local, avg_cost_base,
                                bought_today_qty, last_buy_date, last_mark_local, last_mark_as_of,
                                realized_pnl_base, updated_at)
                               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                               ON CONFLICT(symbol) DO UPDATE SET
                                 qty=excluded.qty,
                                 avg_cost_local=excluded.avg_cost_local,
                                 avg_cost_base=excluded.avg_cost_base,
                                 bought_today_qty=excluded.bought_today_qty,
                                 last_buy_date=excluded.last_buy_date,
                                 last_mark_local=excluded.last_mark_local,
                                 last_mark_as_of=excluded.last_mark_as_of,
                                 updated_at=excluded.updated_at""",
                            (
                                norm_symbol, mkt, currency, new_qty, new_avg_local, new_avg_base,
                                prev_bought_today + qty, today, exec_price, now, prev_realized, now,
                            ),
                        )
                        conn.execute(
                            """INSERT INTO paper_cash_ledger
                               (event_type, amount_base, balance_after_base, order_id, symbol,
                                market, currency, fx_rate, note, created_at)
                               VALUES ('BUY_DEBIT', ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                            (
                                -total_debit, new_cash_base, order_id, norm_symbol, mkt, currency, fx_rate,
                                f"买入 {norm_symbol} {qty}股 @ {exec_price} {currency}（费用 {fee_base:.2f} CNY）",
                                now,
                            ),
                        )
                    else:
                        assert pos is not None
                        net_credit = _round2(gross_base - fee_base)
                        new_cash_base = _round2(cash_base + net_credit)
                        cost_basis_base = float(pos["avg_cost_base"]) * qty
                        realized_pnl_base = _round2(net_credit - cost_basis_base)
                        new_qty = int(pos["qty"]) - qty
                        new_realized_pos = _round2(float(pos["realized_pnl_base"]) + realized_pnl_base)
                        if new_qty <= 0:
                            conn.execute("DELETE FROM paper_positions WHERE symbol = ?", (norm_symbol,))
                        else:
                            bought_today = int(pos["bought_today_qty"]) if pos.get("last_buy_date") == today else 0
                            conn.execute(
                                """UPDATE paper_positions
                                   SET qty = ?, bought_today_qty = ?, last_mark_local = ?,
                                       last_mark_as_of = ?, realized_pnl_base = ?, updated_at = ?
                                   WHERE symbol = ?""",
                                (new_qty, min(bought_today, new_qty), exec_price, now, new_realized_pos, now, norm_symbol),
                            )
                        conn.execute(
                            """INSERT INTO paper_cash_ledger
                               (event_type, amount_base, balance_after_base, order_id, symbol,
                                market, currency, fx_rate, note, created_at)
                               VALUES ('SELL_CREDIT', ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                            (
                                net_credit, new_cash_base, order_id, norm_symbol, mkt, currency, fx_rate,
                                f"卖出 {norm_symbol} {qty}股 @ {exec_price} {currency}（已实现盈亏 {realized_pnl_base:+.2f} CNY）",
                                now,
                            ),
                        )

                    new_total_realized = _round2(float(acct["realized_pnl_base"]) + realized_pnl_base)
                    new_total_fees = _round2(float(acct["total_fees_base"]) + fee_base)
                    conn.execute(
                        """UPDATE paper_account
                           SET cash_base = ?, realized_pnl_base = ?, total_fees_base = ?, updated_at = ?
                           WHERE id = 1""",
                        (new_cash_base, new_total_realized, new_total_fees, now),
                    )

                    conn.execute(
                        """INSERT INTO paper_orders
                           (order_id, client_order_id, symbol, market, currency, side, order_type,
                            qty, limit_price, fill_price, filled_qty, status, fx_rate, fx_source,
                            fx_as_of, notional_local, notional_base, fee_local, fee_base,
                            slippage_bps, source_kind, opportunity_id, idempotency_key, reason,
                            reject_reason, created_at, updated_at)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'filled', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)""",
                        (
                            order_id, cid, norm_symbol, mkt, currency, side_u, otype,
                            qty, limit_price, exec_price, qty, fx_rate, fx_source, fx_as_of,
                            gross_local, gross_base, fee_local, fee_base, slippage_bps,
                            source_kind, opportunity_id, idempotency_key, reason, now, now,
                        ),
                    )
                    fill_id = f"PFILL-{uuid.uuid4().hex[:12].upper()}"
                    conn.execute(
                        """INSERT INTO paper_fills
                           (fill_id, order_id, symbol, market, currency, side, qty, price_local,
                            fx_rate, fx_source, fx_as_of, gross_local, gross_base, fee_local,
                            fee_base, commission_local, stamp_duty_local, realized_pnl_base,
                            source_kind, opportunity_id, created_at)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (
                            fill_id, order_id, norm_symbol, mkt, currency, side_u, qty, exec_price,
                            fx_rate, fx_source, fx_as_of, gross_local, gross_base, fee_local,
                            fee_base, fees["commission_local"], fees["stamp_duty_local"],
                            realized_pnl_base, source_kind, opportunity_id, now,
                        ),
                    )
                    fill_dict = dict(
                        conn.execute("SELECT * FROM paper_fills WHERE fill_id = ?", (fill_id,)).fetchone()
                    )
                else:
                    # 限价挂单（未立即成交）
                    conn.execute(
                        """INSERT INTO paper_orders
                           (order_id, client_order_id, symbol, market, currency, side, order_type,
                            qty, limit_price, fill_price, filled_qty, status, fx_rate, fx_source,
                            fx_as_of, notional_local, notional_base, fee_local, fee_base,
                            slippage_bps, source_kind, opportunity_id, idempotency_key, reason,
                            reject_reason, created_at, updated_at)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 0, 'submitted', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)""",
                        (
                            order_id, cid, norm_symbol, mkt, currency, side_u, otype,
                            qty, limit_price, fx_rate, fx_source, fx_as_of,
                            gross_local, gross_base, fee_local, fee_base, slippage_bps,
                            source_kind, opportunity_id, idempotency_key, reason, now, now,
                        ),
                    )

                self._upsert_equity_mark(conn, fx_map, today, now)
                conn.execute("COMMIT")
                order_dict = dict(
                    conn.execute("SELECT * FROM paper_orders WHERE order_id = ?", (order_id,)).fetchone()
                )
                summary = self._summary_in_conn(conn, fx_map, today)
                return {
                    "order": order_dict,
                    "fill": fill_dict,
                    "replayed": False,
                    "account": summary,
                }
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            finally:
                conn.close()

    def cancel_order(self, order_id: str) -> dict[str, Any]:
        oid = str(order_id or "").strip()
        if not oid:
            raise PaperOrderError("paper/invalid-order-id", "order_id 不能为空")
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT * FROM paper_orders WHERE order_id = ? OR client_order_id = ?",
                    (oid, oid),
                ).fetchone()
                if row is None:
                    raise PaperOrderError("paper/order-not-found", f"未找到订单 {oid}")
                order = dict(row)
                if order["status"] not in ("submitted", "partial"):
                    raise PaperOrderError(
                        "paper/order-not-cancellable",
                        f"订单 {order['order_id']} 当前状态为 {order['status']}，不可撤单",
                    )
                now = _utc_now()
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "UPDATE paper_orders SET status = 'cancelled', updated_at = ? WHERE order_id = ?",
                    (now, order["order_id"]),
                )
                conn.execute("COMMIT")
                updated = dict(
                    conn.execute("SELECT * FROM paper_orders WHERE order_id = ?", (order["order_id"],)).fetchone()
                )
                return {"order": updated, "account": self._summary_in_conn(conn, self.fx_rates(), self._today_fn())}
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            finally:
                conn.close()

    def update_marks(self, price_map: dict[str, float]) -> dict[str, Any]:
        """用最新真实行情价更新持仓盯市价并刷新当日权益快照。"""
        if not isinstance(price_map, dict) or not price_map:
            return self.account_summary()
        now = _utc_now()
        today = self._today_fn()
        fx_map = self.fx_rates()
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                for raw_sym, raw_px in price_map.items():
                    try:
                        sym = normalize_symbol(raw_sym)
                        px = float(raw_px)
                    except (PaperOrderError, TypeError, ValueError):
                        continue
                    if not math.isfinite(px) or px <= 0:
                        continue
                    conn.execute(
                        "UPDATE paper_positions SET last_mark_local = ?, last_mark_as_of = ?, updated_at = ? WHERE symbol = ?",
                        (_round4(px), now, now, sym),
                    )
                self._upsert_equity_mark(conn, fx_map, today, now)
                conn.execute("COMMIT")
                return self._summary_in_conn(conn, fx_map, today)
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            finally:
                conn.close()

    # ------------------------------------------------------------------
    # 查询与汇总
    # ------------------------------------------------------------------
    def _reserved_buy_cash(self, conn: sqlite3.Connection) -> float:
        row = conn.execute(
            """SELECT COALESCE(SUM(notional_base + fee_base), 0.0) AS reserved
               FROM paper_orders
               WHERE side = 'BUY' AND status IN ('submitted', 'partial')"""
        ).fetchone()
        return float(row["reserved"] if row else 0.0)

    def _positions_in_conn(
        self,
        conn: sqlite3.Connection,
        fx_map: dict[str, dict[str, Any]],
        today: str,
        market: str | None = None,
    ) -> list[dict[str, Any]]:
        rows = conn.execute("SELECT * FROM paper_positions WHERE qty > 0 ORDER BY symbol").fetchall()
        out = []
        want_chain = market_chain(market) if market else None
        for r in rows:
            p = dict(r)
            chain = market_chain(p["market"])
            if want_chain and chain != want_chain:
                continue
            currency = p["currency"]
            fx_rate = float((fx_map.get(currency) or {}).get("rate") or FALLBACK_FX_TO_CNY.get(currency, 1.0))
            mark_local = float(p["last_mark_local"]) if p.get("last_mark_local") else float(p["avg_cost_local"])
            qty = int(p["qty"])
            sellable = self._sellable_qty(p, today)
            mv_local = _round2(qty * mark_local)
            mv_base = _round2(mv_local * fx_rate)
            cost_base = _round2(qty * float(p["avg_cost_base"]))
            unrealized_base = _round2(mv_base - cost_base)
            unrealized_pct = _round4((unrealized_base / cost_base) * 100.0) if cost_base > 0 else 0.0
            out.append({
                "symbol": p["symbol"],
                "code": p["symbol"],
                "market": p["market"],
                "market_chain": chain,
                "currency": currency,
                "qty": qty,
                "qty_avbl": sellable,
                "sellable_qty": sellable,
                "t1_locked_qty": max(0, qty - sellable),
                "avg_cost_local": _round4(p["avg_cost_local"]),
                "cost_price": _round4(p["avg_cost_local"]),
                "avg_cost_base": _round4(p["avg_cost_base"]),
                "cur_price": _round4(mark_local),
                "mark_price_local": _round4(mark_local),
                "mark_as_of": p.get("last_mark_as_of"),
                "fx_rate": fx_rate,
                "mv_local": mv_local,
                "mv": mv_base,
                "mv_base": mv_base,
                "cost_base": cost_base,
                "unrealized_pnl_base": unrealized_base,
                "unrealized_pnl_pct": unrealized_pct,
                "pl_val": unrealized_base,
                "pl_ratio": unrealized_pct,
                "realized_pnl_base": _round2(p["realized_pnl_base"]),
                "updated_at": p["updated_at"],
            })
        return out

    def _upsert_equity_mark(
        self,
        conn: sqlite3.Connection,
        fx_map: dict[str, dict[str, Any]],
        today: str,
        now: str,
    ) -> None:
        acct = self._read_account_row(conn)
        positions = self._positions_in_conn(conn, fx_map, today)
        mv_base = _round2(sum(p["mv_base"] for p in positions))
        unrealized = _round2(sum(p["unrealized_pnl_base"] for p in positions))
        cash_base = _round2(acct["cash_base"])
        total_equity = _round2(cash_base + mv_base)
        conn.execute(
            """INSERT OR REPLACE INTO paper_equity_marks
               (date, total_equity_base, cash_base, market_value_base,
                unrealized_pnl_base, realized_pnl_base, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (today, total_equity, cash_base, mv_base, unrealized, _round2(acct["realized_pnl_base"]), now),
        )

    def _summary_in_conn(
        self,
        conn: sqlite3.Connection,
        fx_map: dict[str, dict[str, Any]],
        today: str,
    ) -> dict[str, Any]:
        acct = self._read_account_row(conn)
        positions = self._positions_in_conn(conn, fx_map, today)
        reserved_buy = _round2(self._reserved_buy_cash(conn))
        cash_base = _round2(acct["cash_base"])
        available_cash_base = _round2(max(0.0, cash_base - reserved_buy))
        mv_base = _round2(sum(p["mv_base"] for p in positions))
        unrealized_base = _round2(sum(p["unrealized_pnl_base"] for p in positions))
        realized_base = _round2(acct["realized_pnl_base"])
        total_fees_base = _round2(acct["total_fees_base"])
        initial_cap = _round2(acct["initial_capital"])
        total_equity_base = _round2(cash_base + mv_base)
        total_pnl_base = _round2(total_equity_base - initial_cap)
        total_return_pct = _round4((total_pnl_base / initial_cap) * 100.0) if initial_cap > 0 else 0.0

        # 按市场拆解持仓分布（共享同一笔 100k CNY 现金池）
        breakdown: dict[str, dict[str, Any]] = {}
        for chain, curr in (("SH", "CNY"), ("HK", "HKD"), ("US", "USD")):
            chain_pos = [p for p in positions if p["market_chain"] == chain]
            c_mv_local = _round2(sum(p["mv_local"] for p in chain_pos))
            c_mv_base = _round2(sum(p["mv_base"] for p in chain_pos))
            c_upnl = _round2(sum(p["unrealized_pnl_base"] for p in chain_pos))
            breakdown[chain] = {
                "market": chain,
                "currency": curr,
                "fx_rate": float((fx_map.get(curr) or {}).get("rate") or 1.0),
                "positions_count": len(chain_pos),
                "market_value_local": c_mv_local,
                "market_value_base": c_mv_base,
                "unrealized_pnl_base": c_upnl,
                "exposure_pct": _round4((c_mv_base / total_equity_base) * 100.0) if total_equity_base > 0 else 0.0,
            }

        open_orders = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM paper_orders WHERE status IN ('submitted', 'partial') ORDER BY created_at DESC"
            ).fetchall()
        ]
        order_count = int(conn.execute("SELECT COUNT(*) FROM paper_orders").fetchone()[0])
        fill_count = int(conn.execute("SELECT COUNT(*) FROM paper_fills").fetchone()[0])
        auto_count = int(conn.execute("SELECT COUNT(*) FROM paper_auto_executions").fetchone()[0])
        auto_executed_count = int(
            conn.execute("SELECT COUNT(*) FROM paper_auto_executions WHERE status = 'executed'").fetchone()[0]
        )

        return {
            "engine": "local_paper_sqlite",
            "mode": "sim",
            "shared_pool": True,
            "base_currency": acct["base_currency"],
            "initial_capital": initial_cap,
            "cash_base": cash_base,
            "reserved_cash_base": reserved_buy,
            "available_cash_base": available_cash_base,
            "market_value_base": mv_base,
            "total_equity_base": total_equity_base,
            "unrealized_pnl_base": unrealized_base,
            "realized_pnl_base": realized_base,
            "total_pnl_base": total_pnl_base,
            "total_return_pct": total_return_pct,
            "total_fees_base": total_fees_base,
            "exposure_pct": _round4((mv_base / total_equity_base) * 100.0) if total_equity_base > 0 else 0.0,
            "cash_ratio_pct": _round4((cash_base / total_equity_base) * 100.0) if total_equity_base > 0 else 100.0,
            "auto_trade_enabled": bool(acct["config"]["auto_trade_enabled"]),
            "config": acct["config"],
            "fx_rates": fx_map,
            "market_breakdown": breakdown,
            "positions": positions,
            "open_orders": open_orders,
            "counts": {
                "positions": len(positions),
                "open_orders": len(open_orders),
                "total_orders": order_count,
                "total_fills": fill_count,
                "auto_executions": auto_count,
                "auto_executed": auto_executed_count,
            },
            "db_path": str(self.db_file),
            "source": "local/paper_trading.db",
            "as_of": _utc_now(),
        }

    def account_summary(self, *, force_refresh_fx: bool = False) -> dict[str, Any]:
        fx_map = self.fx_rates(force_refresh=force_refresh_fx)
        today = self._today_fn()
        with self._lock:
            conn = self._connect()
            try:
                return self._summary_in_conn(conn, fx_map, today)
            finally:
                conn.close()

    def list_orders(self, *, market: str | None = None, status: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit or 100), 500))
        clauses = []
        params: list[Any] = []
        if market:
            chain = market_chain(market)
            if chain == "SH":
                clauses.append("market IN ('SH', 'SZ', 'BJ')")
            else:
                clauses.append("market = ?")
                params.append(chain)
        if status:
            clauses.append("status = ?")
            params.append(str(status).strip().lower())
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    f"SELECT * FROM paper_orders {where} ORDER BY created_at DESC LIMIT ?",
                    params,
                ).fetchall()
                return [dict(r) for r in rows]
            finally:
                conn.close()

    def list_fills(self, *, market: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit or 100), 500))
        clauses = []
        params: list[Any] = []
        if market:
            chain = market_chain(market)
            if chain == "SH":
                clauses.append("market IN ('SH', 'SZ', 'BJ')")
            else:
                clauses.append("market = ?")
                params.append(chain)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    f"SELECT * FROM paper_fills {where} ORDER BY created_at DESC LIMIT ?",
                    params,
                ).fetchall()
                return [dict(r) for r in rows]
            finally:
                conn.close()

    def list_cash_ledger(self, *, limit: int = 100) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit or 100), 500))
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    "SELECT * FROM paper_cash_ledger ORDER BY id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
                return [dict(r) for r in rows]
            finally:
                conn.close()

    def list_auto_executions(self, *, market: str | None = None, status: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit or 100), 500))
        clauses = []
        params: list[Any] = []
        if market:
            chain = market_chain(market)
            if chain == "SH":
                clauses.append("market IN ('SH', 'SZ', 'BJ')")
            else:
                clauses.append("market = ?")
                params.append(chain)
        if status:
            clauses.append("status = ?")
            params.append(str(status).strip().lower())
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    f"SELECT * FROM paper_auto_executions {where} ORDER BY id DESC LIMIT ?",
                    params,
                ).fetchall()
                out = []
                for r in rows:
                    item = dict(r)
                    try:
                        item["detail"] = json.loads(item.pop("detail_json") or "{}")
                    except ValueError:
                        item["detail"] = {}
                    out.append(item)
                return out
            finally:
                conn.close()

    def get_auto_execution_by_key(self, idempotency_key: str) -> dict[str, Any] | None:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT * FROM paper_auto_executions WHERE idempotency_key = ?",
                    (str(idempotency_key),),
                ).fetchone()
                if row is None:
                    return None
                item = dict(row)
                try:
                    item["detail"] = json.loads(item.pop("detail_json") or "{}")
                except ValueError:
                    item["detail"] = {}
                return item
            finally:
                conn.close()

    def record_auto_execution(
        self,
        *,
        idempotency_key: str,
        opportunity_id: str | None,
        source_kind: str,
        symbol: str,
        market: str,
        action: str,
        status: str,
        order_id: str | None = None,
        qty: int = 0,
        price_local: float | None = None,
        notional_base: float = 0.0,
        reason: str = "",
        detail: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        now = _utc_now()
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    """INSERT OR IGNORE INTO paper_auto_executions
                       (idempotency_key, opportunity_id, source_kind, symbol, market, action,
                        status, order_id, qty, price_local, notional_base, reason, detail_json, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        str(idempotency_key),
                        opportunity_id,
                        str(source_kind),
                        str(symbol),
                        str(market),
                        str(action),
                        str(status),
                        order_id,
                        int(qty or 0),
                        float(price_local) if price_local is not None else None,
                        _round2(notional_base or 0.0),
                        str(reason or "")[:300],
                        json.dumps(detail or {}, ensure_ascii=False),
                        now,
                    ),
                )
                conn.execute("COMMIT")
                row = conn.execute(
                    "SELECT * FROM paper_auto_executions WHERE idempotency_key = ?",
                    (str(idempotency_key),),
                ).fetchone()
                item = dict(row)
                try:
                    item["detail"] = json.loads(item.pop("detail_json") or "{}")
                except ValueError:
                    item["detail"] = {}
                return item
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            finally:
                conn.close()

    def last_auto_execution_for_symbol(self, symbol: str) -> dict[str, Any] | None:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    """SELECT * FROM paper_auto_executions
                       WHERE symbol = ? AND status = 'executed'
                       ORDER BY id DESC LIMIT 1""",
                    (symbol,),
                ).fetchone()
                return dict(row) if row is not None else None
            finally:
                conn.close()

    # ------------------------------------------------------------------
    # 工作台 / V3 兼容读视图（替代原有富途模拟/实盘账户返回形状）
    # ------------------------------------------------------------------
    def positions_groups_view(self, market: str | None = None) -> dict[str, Any]:
        summary = self.account_summary()
        groups = []
        want_chain = market_chain(market) if market else None
        for chain in ("SH", "HK", "US"):
            if want_chain and chain != want_chain:
                continue
            rows = [p for p in summary["positions"] if p["market_chain"] == chain]
            groups.append({
                "acc_id": CHAIN_ACCOUNT_IDS[chain],
                "market": chain,
                "market_id": CHAIN_MARKET_IDS[chain],
                "currency": MARKET_CURRENCY[chain],
                "base_currency": summary["base_currency"],
                "fx_rate": summary["market_breakdown"][chain]["fx_rate"],
                "positions": rows,
                "rows": rows,
                "subtotal_local": summary["market_breakdown"][chain]["market_value_local"],
                "subtotal_base": summary["market_breakdown"][chain]["market_value_base"],
            })
        return {
            "mode": "sim",
            "engine": "local_paper_sqlite",
            "source": "local/paper_trading.db",
            "as_of": summary["as_of"],
            "stale": False,
            "shared_pool": True,
            "base_currency": summary["base_currency"],
            "fx_rates": summary["fx_rates"],
            "account": {
                "initial_capital": summary["initial_capital"],
                "cash_base": summary["cash_base"],
                "available_cash_base": summary["available_cash_base"],
                "market_value_base": summary["market_value_base"],
                "total_equity_base": summary["total_equity_base"],
                "unrealized_pnl_base": summary["unrealized_pnl_base"],
                "realized_pnl_base": summary["realized_pnl_base"],
                "total_return_pct": summary["total_return_pct"],
            },
            "groups": groups,
            "counts": {
                "accounts": len(groups),
                "positions": len(summary["positions"]),
            },
            "errors": [],
        }

    def funds_groups_view(self) -> dict[str, Any]:
        summary = self.account_summary()
        groups = []
        for chain in ("SH", "HK", "US"):
            curr = MARKET_CURRENCY[chain]
            fx_rate = float((summary["fx_rates"].get(curr) or {}).get("rate") or 1.0)
            avail_local = _round2(summary["available_cash_base"] / fx_rate) if fx_rate > 0 else 0.0
            total_local = _round2(summary["total_equity_base"] / fx_rate) if fx_rate > 0 else 0.0
            long_mv_local = summary["market_breakdown"][chain]["market_value_local"]
            groups.append({
                "acc_id": CHAIN_ACCOUNT_IDS[chain],
                "market": chain,
                "market_id": CHAIN_MARKET_IDS[chain],
                "currency": curr,
                "shared_pool": True,
                "fx_rate": fx_rate,
                "cash": {
                    "balance": summary["cash_base"],
                    "cash": summary["cash_base"],
                    "available_funds": summary["available_cash_base"],
                    "max_power_long": summary["available_cash_base"],
                    "power": summary["available_cash_base"],
                    "available_local": avail_local,
                    "total_asset": summary["total_equity_base"],
                    "total_assets": summary["total_equity_base"],
                    "total_asset_local": total_local,
                    "long_mv": summary["market_breakdown"][chain]["market_value_base"],
                    "long_mv_local": long_mv_local,
                    "mv": summary["market_value_base"],
                    "currency": summary["base_currency"],
                    "local_currency": curr,
                },
            })
        return {
            "mode": "sim",
            "engine": "local_paper_sqlite",
            "source": "local/paper_trading.db",
            "as_of": summary["as_of"],
            "shared_pool": True,
            "base_currency": summary["base_currency"],
            "initial_capital": summary["initial_capital"],
            "total_equity_base": summary["total_equity_base"],
            "cash_base": summary["cash_base"],
            "available_cash_base": summary["available_cash_base"],
            "fx_rates": summary["fx_rates"],
            "groups": groups,
            "errors": [],
        }

    def orders_groups_view(self, *, only_open: bool = False, market: str | None = None, limit: int = 100) -> dict[str, Any]:
        orders = self.list_orders(market=market, limit=limit)
        if only_open:
            orders = [o for o in orders if o["status"] in ("submitted", "partial")]
        want_chain = market_chain(market) if market else None
        groups = []
        for chain in ("SH", "HK", "US"):
            if want_chain and chain != want_chain:
                continue
            rows = [
                {
                    **o,
                    "code": o["symbol"],
                    "order_side": 1 if o["side"] == "BUY" else 2,
                    "dealt_qty": o["filled_qty"],
                    "dealt_avg_price": o["fill_price"] or o["limit_price"],
                    "price": o["limit_price"] or o["fill_price"],
                }
                for o in orders
                if market_chain(o["market"]) == chain
            ]
            groups.append({
                "acc_id": CHAIN_ACCOUNT_IDS[chain],
                "market": chain,
                "market_id": CHAIN_MARKET_IDS[chain],
                "rows": rows,
                "orders": rows,
            })
        return {
            "mode": "sim",
            "engine": "local_paper_sqlite",
            "source": "local/paper_trading.db",
            "as_of": _utc_now(),
            "groups": groups,
            "errors": [],
        }

    def deals_groups_view(self, *, today_only: bool = False, market: str | None = None, limit: int = 100) -> dict[str, Any]:
        fills = self.list_fills(market=market, limit=limit)
        if today_only:
            today = self._today_fn()
            # created_at 是 UTC ISO，同时接受今日日期前缀
            utc_today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            fills = [f for f in fills if str(f.get("created_at", "")).startswith((today, utc_today))]
        want_chain = market_chain(market) if market else None
        groups = []
        for chain in ("SH", "HK", "US"):
            if want_chain and chain != want_chain:
                continue
            rows = [
                {
                    **f,
                    "code": f["symbol"],
                    "price": f["price_local"],
                    "dealt_qty": f["qty"],
                    "dealt_avg_price": f["price_local"],
                    "trd_side": f["side"],
                }
                for f in fills
                if market_chain(f["market"]) == chain
            ]
            groups.append({
                "acc_id": CHAIN_ACCOUNT_IDS[chain],
                "market": chain,
                "market_id": CHAIN_MARKET_IDS[chain],
                "rows": rows,
                "deals": rows,
            })
        return {
            "mode": "sim",
            "engine": "local_paper_sqlite",
            "source": "local/paper_trading.db",
            "as_of": _utc_now(),
            "groups": groups,
            "errors": [],
        }

    def max_qty_view(self, *, symbol: str, price: float) -> dict[str, Any]:
        norm = normalize_symbol(symbol)
        mkt = norm.split(".", 1)[0]
        chain = market_chain(mkt)
        curr = currency_of_market(mkt)
        px = float(price)
        if not math.isfinite(px) or px <= 0:
            raise PaperOrderError("paper/invalid-price", "price 必须为正数")
        summary = self.account_summary()
        fx_rate = float((summary["fx_rates"].get(curr) or {}).get("rate") or 1.0)
        lot = lot_size_for(norm)
        avail_base = float(summary["available_cash_base"])
        avail_local = avail_base / fx_rate if fx_rate > 0 else 0.0
        slip_bps = float(summary["config"].get("slippage_bps", 5.0))
        eff_price = px * (1.0 + slip_bps / 10_000.0)
        raw_lots = int(avail_local // (eff_price * lot)) if eff_price > 0 else 0
        max_buy = raw_lots * lot
        while max_buy > 0:
            fees = calc_fees(mkt, "BUY", max_buy, eff_price)
            need_base = (max_buy * eff_price + fees["total_fee_local"]) * fx_rate
            if need_base <= avail_base + 1e-6:
                break
            max_buy -= lot
        pos = next((p for p in summary["positions"] if p["symbol"] == norm), None)
        max_sell = int(pos["sellable_qty"]) if pos else 0
        return {
            "mode": "sim",
            "engine": "local_paper_sqlite",
            "source": "local/paper_trading.db",
            "as_of": summary["as_of"],
            "groups": [
                {
                    "acc_id": CHAIN_ACCOUNT_IDS[chain],
                    "market": chain,
                    "symbol": norm,
                    "currency": curr,
                    "fx_rate": fx_rate,
                    "lot_size": lot,
                    "max_cash_buy": max_buy,
                    "max_sell": max_sell,
                    "available_cash_base": avail_base,
                }
            ],
            "errors": [],
        }

    def equity_curve_view(self, window: int = 250) -> dict[str, Any]:
        """返回与工作台 ``equity`` 端点完全兼容的本地权益曲线视图。"""
        summary = self.account_summary()
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    "SELECT * FROM paper_equity_marks ORDER BY date ASC LIMIT ?",
                    (max(1, min(int(window or 250), 1000)),),
                ).fetchall()
            finally:
                conn.close()
        points = []
        peak = -math.inf
        max_dd = 0.0
        for r in rows:
            eq = float(r["total_equity_base"])
            peak = max(peak, eq)
            dd = (eq / peak - 1.0) if peak > 0 else 0.0
            max_dd = min(max_dd, dd)
            points.append({
                "t": r["date"],
                "equity": _round2(eq),
                "cash": _round2(r["cash_base"]),
                "mv": _round2(r["market_value_base"]),
                "dd": round(dd, 5),
            })
        if not points:
            points = [{
                "t": self._today_fn(),
                "equity": summary["total_equity_base"],
                "cash": summary["cash_base"],
                "mv": summary["market_value_base"],
                "dd": 0.0,
            }]
        day_pnl = 0.0
        if len(points) >= 2:
            day_pnl = _round2(points[-1]["equity"] - points[-2]["equity"])
        else:
            day_pnl = summary["total_pnl_base"]
        return {
            "mode": "sim",
            "engine": "local_paper_sqlite",
            "source": "local/paper_trading.db",
            "as_of": summary["as_of"],
            "base_currency": summary["base_currency"],
            "initial": summary["initial_capital"],
            "current": summary["total_equity_base"],
            "cash": summary["cash_base"],
            "available_cash": summary["available_cash_base"],
            "market_value": summary["market_value_base"],
            "day_pnl": day_pnl,
            "unrealized_pnl": summary["unrealized_pnl_base"],
            "realized_pnl": summary["realized_pnl_base"],
            "total_return": round(summary["total_return_pct"] / 100.0, 6),
            "total_return_pct": summary["total_return_pct"],
            "max_drawdown": round(max_dd, 5),
            "max_drawdown_pct": round(abs(max_dd) * 100.0, 4),
            "points": points,
            "count": len(points),
            "tickers": [p["symbol"] for p in summary["positions"]],
            "fx_rates": summary["fx_rates"],
        }


def get_engine(home: str | Path | None = None) -> PaperTradingEngine:
    """按归一化 db 路径缓存并返回进程内共享引擎实例。"""
    db = str(paper_db_path(home).resolve())
    with _ENGINE_LOCK:
        inst = _ENGINES.get(db)
        if inst is None:
            inst = PaperTradingEngine(home=home, db_file=db)
            _ENGINES[db] = inst
        return inst
