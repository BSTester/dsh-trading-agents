// V3 工作台「本地模拟交易与自动执行」页（Ant Design Pro）。
//
// 完全本地化的 SQLite 多市场模拟交易中心：
//   ① 100,000 CNY 统一共享资金池 KPI（总资产 / 可用现金 / 持仓市值 / 浮动盈亏 / 已实现盈亏 / 累计收益率）
//      + 自动交易总开关（默认开启）+ 一键扫描三市场机会并自动交易 + 重置 10 万本金
//   ② 多币种汇率栏（CNY / HKD / USD，诚实标注来源、as_of 与是否静态兜底）
//   ③ 港股（HK）/ 美股（US）/ A 股（SH/SZ）跨市场敞口分布卡
//   ④ 本地模拟盘手工下单票据（支持 MARKET/LIMIT、A 股 100 股+T+1、港股手数、美股 1 股）
//   ⑤ 五标签页响应式表格：跨市场持仓 / 自动交易审计日志 / 委托记录（含撤单）/ 成交明细 / 资金流水
//
// 已彻底移除富途下单与实盘模式切换；写动作仅在用户显式点击事件中触发。
import React from "react";
import {
  Alert, Badge, Button, Card, Col, Descriptions, Empty, Input, InputNumber, Modal,
  Row, Select, Space, Statistic, Switch, Table, Tabs, Tag, Tooltip, Typography,
} from "antd";
import { ProCard } from "@ant-design/pro-components";
import { useV3, postV3, fmt, noSourceText } from "../services/api.js";
import { useMarket } from "../services/marketContext.jsx";
import { isBlockedStage, orderIndustryView } from "../lib/risk-labels.js";

const { Text, Title, Paragraph } = Typography;

const C = {
  up: "#3fb950",
  down: "#f8514d",
  amber: "#d9a112",
  blue: "#4c8dff",
  muted: "#8b97a5",
};
const MONO = { fontVariantNumeric: "tabular-nums" };

class Block extends React.Component {
  constructor(props) {
    super(props);
    this.state = { error: null };
  }
  static getDerivedStateFromError(error) {
    return { error };
  }
  render() {
    if (this.state.error) {
      return (
        <ProCard title={this.props.title} bordered>
          <Alert
            type="error"
            showIcon
            message={`${this.props.title} 渲染失败`}
            description={String((this.state.error && this.state.error.message) || this.state.error)}
          />
        </ProCard>
      );
    }
    return this.props.children;
  }
}

const MARKET_META = {
  SH: { name: "A 股（沪/深）", currency: "CNY", rule: "100 股整数倍 · T+1 卖出" },
  HK: { name: "港股（HK）", currency: "HKD", rule: "按标的手数 · T+0 卖出" },
  US: { name: "美股（US）", currency: "USD", rule: "1 股起买 · T+0 卖出" },
};

const QUICK_SYMBOLS = [
  { symbol: "SH.601318", label: "中国平安 (A股)", qty: 100, price: 52 },
  { symbol: "SZ.000001", label: "平安银行 (A股)", qty: 200, price: 11.5 },
  { symbol: "HK.00700", label: "腾讯控股 (港股)", qty: 100, price: 390 },
  { symbol: "HK.01810", label: "小米集团 (港股)", qty: 200, price: 28 },
  { symbol: "US.AAPL", label: "苹果 (美股)", qty: 5, price: 230 },
  { symbol: "US.NVDA", label: "英伟达 (美股)", qty: 10, price: 135 },
];

const AUTO_STATUS_TAG = {
  executed: { color: "success", text: "已自动成交" },
  skipped: { color: "default", text: "已跳过" },
  rejected: { color: "error", text: "风控/规则拒单" },
  duplicate_skipped: { color: "processing", text: "幂等去重" },
};

const ORDER_STATUS_TAG = {
  filled: { color: "success", text: "全部成交" },
  submitted: { color: "processing", text: "挂单在途" },
  partial: { color: "warning", text: "部分成交" },
  cancelled: { color: "default", text: "已撤单" },
  rejected: { color: "error", text: "已拒绝" },
};

const SOURCE_LABEL = {
  strategy_run: "策略流水线",
  pi_brain: "Pi 单大脑",
  opportunity_scan: "三市场扫描",
  research_proposal: "研究提案",
  factor_signal: "因子信号",
  manual: "手工委托",
  workbench: "工作台委托",
};

function pnlColor(v) {
  const n = Number(v);
  if (!Number.isFinite(n) || n === 0) return undefined;
  return n > 0 ? C.up : C.down;
}

function moneyCny(v) {
  const n = Number(v);
  if (!Number.isFinite(n)) return "—";
  return `¥${n.toLocaleString("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
}

function signedCny(v) {
  const n = Number(v);
  if (!Number.isFinite(n)) return "—";
  const sign = n > 0 ? "+" : n < 0 ? "-" : "";
  return `${sign}¥${Math.abs(n).toLocaleString("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
}

export default function ExecutionPage() {
  const { market } = useMarket();
  const account = useV3("paper/account", {});
  const orders = useV3("paper/orders", { limit: 100 });
  const fills = useV3("paper/fills", { limit: 100 });
  const ledger = useV3("paper/ledger", { limit: 100 });
  const autoTrades = useV3("paper/auto-trades", { limit: 100 });
  const omsRes = useV3("execution", {});
  const [selectedOmsId, setSelectedOmsId] = React.useState(null);

  const [marketFilter, setMarketFilter] = React.useState("ALL");
  const prevMarketRef = React.useRef(market);
  const [symbol, setSymbol] = React.useState("US.AAPL");
  const [side, setSide] = React.useState("BUY");
  const [orderType, setOrderType] = React.useState("MARKET");
  const [qty, setQty] = React.useState(5);
  const [price, setPrice] = React.useState(230);
  const [reason, setReason] = React.useState("");
  const [busy, setBusy] = React.useState(null);
  const [feedback, setFeedback] = React.useState(null);
  const [resetOpen, setResetOpen] = React.useState(false);
  const [resetCap, setResetCap] = React.useState(100000);
  const anyBusy = Boolean(busy);

  // 顶部市场切换联动：切市场时自动同步账本筛选与快捷下单默认标的（首屏默认 ALL 查看共享三市场）
  React.useEffect(() => {
    if (prevMarketRef.current === market) return;
    prevMarketRef.current = market;
    setMarketFilter(market);
    const preset = QUICK_SYMBOLS.find((q) =>
      market === "SH" ? q.symbol.startsWith("SH.") || q.symbol.startsWith("SZ.") : q.symbol.startsWith(`${market}.`),
    );
    if (preset) {
      setSymbol(preset.symbol);
      setQty(preset.qty);
      setPrice(preset.price);
    }
  }, [market]);

  const acct = account.value && account.value.ok ? account.value : null;
  const fxRates = (acct && acct.fx_rates) || {};
  const breakdown = (acct && acct.market_breakdown) || {};
  const allPositions = Array.isArray(acct?.positions) ? acct.positions : [];
  const allOrders = Array.isArray(orders.value?.items) ? orders.value.items : [];
  const allFills = Array.isArray(fills.value?.items) ? fills.value.items : [];
  const allLedger = Array.isArray(ledger.value?.items) ? ledger.value.items : [];
  const allAuto = Array.isArray(autoTrades.value?.items) ? autoTrades.value.items : [];
  const omsOrders = Array.isArray(omsRes.value?.orders) ? omsRes.value.orders : [];
  const current = omsOrders.find((o) => o.id === selectedOmsId) || omsOrders[0] || null;
  const industryOfOrder = orderIndustryView(current);

  const filterByMarket = (rows) =>
    marketFilter === "ALL"
      ? rows
      : rows.filter((r) => String(r.market_chain || r.market || "").toUpperCase() === marketFilter
          || (marketFilter === "SH" && ["SH", "SZ", "BJ"].includes(String(r.market || "").toUpperCase())));

  const positions = filterByMarket(allPositions);
  const orderRows = filterByMarket(allOrders);
  const fillRows = filterByMarket(allFills);
  const autoRows = filterByMarket(allAuto);

  const refreshAll = React.useCallback(async () => {
    await Promise.all([
      account.refresh(),
      orders.refresh(),
      fills.refresh(),
      ledger.refresh(),
      autoTrades.refresh(),
    ]);
  }, [account, orders, fills, ledger, autoTrades]);

  const handleToggleAutoTrade = async (checked) => {
    setBusy("toggle");
    setFeedback(null);
    try {
      const res = await postV3("paper/config", { auto_trade_enabled: checked });
      if (res?.ok) {
        setFeedback({ type: "success", text: `全机会自动交易已${checked ? "开启" : "关闭"}（已持久化至 SQLite）` });
        await refreshAll();
      } else {
        setFeedback({ type: "error", text: res?.error?.message || "更新自动交易开关失败" });
      }
    } catch (err) {
      setFeedback({ type: "error", text: String(err?.message || err) });
    } finally {
      setBusy(null);
    }
  };

  const handlePlaceOrder = async () => {
    if (anyBusy) return;
    const cleanSymbol = String(symbol || "").trim().toUpperCase();
    const numQty = Number(qty);
    const numPrice = price === null || price === "" || price === undefined ? null : Number(price);

    if (!cleanSymbol) {
      setFeedback({ type: "warning", text: "请填写标的代码（如 SH.601318 / HK.00700 / US.AAPL）" });
      return;
    }
    if (!/^(SH|SZ|BJ|HK|US)\.[A-Z0-9._-]+$/.test(cleanSymbol)) {
      setFeedback({ type: "warning", text: `标的代码格式不正确「${cleanSymbol}」，需带市场前缀（如 SH.601318、HK.00700、US.AAPL）` });
      return;
    }
    if (!Number.isInteger(numQty) || numQty <= 0) {
      setFeedback({ type: "warning", text: "委托数量必须为大于 0 的整数股" });
      return;
    }
    if (/^(SH|SZ|BJ)\./.test(cleanSymbol) && side === "BUY" && numQty % 100 !== 0) {
      setFeedback({ type: "warning", text: `A 股买入须为 100 股整数倍（当前填写 ${numQty} 股）` });
      return;
    }
    if (orderType === "LIMIT" && (numPrice === null || !Number.isFinite(numPrice) || numPrice <= 0)) {
      setFeedback({ type: "warning", text: "限价单（LIMIT）必须填写大于 0 的委托价格" });
      return;
    }

    setBusy("order");
    setFeedback(null);
    try {
      const payload = {
        symbol: cleanSymbol,
        side,
        qty: numQty,
        order_type: orderType,
        reason: reason.trim() || "工作台手工本地模拟委托",
      };
      if (numPrice !== null && Number.isFinite(numPrice) && numPrice > 0) {
        payload.price = numPrice;
      }
      const res = await postV3("paper/order", payload);
      if (res?.ok) {
        const ord = res.order || {};
        setFeedback({
          type: "success",
          text: `委托已处理：${ord.order_id} · ${ord.symbol} ${ord.side === "BUY" ? "买入" : "卖出"} ${ord.qty} 股 · 状态=${ord.status}${ord.fill_price ? ` · 成交价 ${ord.fill_price} ${ord.currency}（折合 ${moneyCny(ord.notional_base)}）` : ""}`,
        });
        await refreshAll();
      } else {
        setFeedback({ type: "error", text: `${res?.error?.code || "error"}：${res?.error?.message || "下单失败"}` });
      }
    } catch (err) {
      setFeedback({ type: "error", text: String(err?.message || err) });
    } finally {
      setBusy(null);
    }
  };

  const handleCancelOrder = async (orderId) => {
    setBusy(`cancel-${orderId}`);
    setFeedback(null);
    try {
      const res = await postV3("paper/cancel", { order_id: orderId });
      if (res?.ok) {
        setFeedback({ type: "success", text: `已撤单：${orderId}` });
        await refreshAll();
      } else {
        setFeedback({ type: "error", text: res?.error?.message || "撤单失败" });
      }
    } catch (err) {
      setFeedback({ type: "error", text: String(err?.message || err) });
    } finally {
      setBusy(null);
    }
  };

  const handleScanOpportunities = async () => {
    setBusy("scan");
    setFeedback(null);
    try {
      const res = await postV3("paper/scan-opportunities", {});
      if (res?.ok) {
        const counts = res.auto_trade?.counts || {};
        setFeedback({
          type: "info",
          text: `三市场扫描完成：扫描 ${res.scanned_count || 0} 只标的，发现 ${res.discovered_count || 0} 条机会（成交 ${counts.executed || 0} · 跳过 ${counts.skipped || 0} · 幂等去重 ${counts.duplicate_skipped || 0}）`,
        });
        await refreshAll();
      } else {
        setFeedback({ type: "error", text: res?.error?.message || "扫描机会失败" });
      }
    } catch (err) {
      setFeedback({ type: "error", text: String(err?.message || err) });
    } finally {
      setBusy(null);
    }
  };

  const handleConfirmReset = async () => {
    setBusy("reset");
    setResetOpen(false);
    setFeedback(null);
    try {
      const res = await postV3("paper/reset", { initial_capital: Number(resetCap) || 100000 });
      if (res?.ok) {
        setFeedback({ type: "success", text: `本地模拟账户已重置为 ${moneyCny(res.initial_capital)}（港/美/A 股共享资金池）` });
        await refreshAll();
      } else {
        setFeedback({ type: "error", text: res?.error?.message || "重置账户失败" });
      }
    } catch (err) {
      setFeedback({ type: "error", text: String(err?.message || err) });
    } finally {
      setBusy(null);
    }
  };

  const positionCols = [
    { title: "标的", dataIndex: "symbol", key: "symbol", fixed: "left", render: (v) => <Text strong style={MONO}>{v}</Text> },
    { title: "市场", dataIndex: "market_chain", key: "market_chain", render: (v) => <Tag color="blue">{v}</Tag> },
    { title: "币种", dataIndex: "currency", key: "currency", render: (v) => <Tag>{v}</Tag> },
    { title: "总持仓", dataIndex: "qty", key: "qty", align: "right", render: (v) => <Text style={MONO}>{v}</Text> },
    {
      title: "可卖 / T+1",
      key: "sellable",
      align: "right",
      render: (_, r) => (
        <Space size={4}>
          <Text style={MONO}>{r.sellable_qty}</Text>
          {Number(r.t1_locked_qty) > 0 ? <Tag color="warning">T+1 锁 {r.t1_locked_qty}</Tag> : null}
        </Space>
      ),
    },
    { title: "均价(原币)", dataIndex: "avg_cost_local", key: "avg_cost_local", align: "right", render: (v) => <Text style={MONO}>{fmt.num(v, 3)}</Text> },
    { title: "现价(原币)", dataIndex: "mark_price_local", key: "mark_price_local", align: "right", render: (v) => <Text style={MONO}>{fmt.num(v, 3)}</Text> },
    { title: "汇率", dataIndex: "fx_rate", key: "fx_rate", align: "right", render: (v) => <Text type="secondary" style={MONO}>{fmt.num(v, 4)}</Text> },
    { title: "市值(CNY)", dataIndex: "mv_base", key: "mv_base", align: "right", render: (v) => <Text strong style={MONO}>{moneyCny(v)}</Text> },
    {
      title: "浮动盈亏(CNY)",
      key: "upnl",
      align: "right",
      render: (_, r) => (
        <Text style={{ ...MONO, color: pnlColor(r.unrealized_pnl_base) }}>
          {`${signedCny(r.unrealized_pnl_base)} (${fmt.signed(r.unrealized_pnl_pct, 2, "%")})`}
        </Text>
      ),
    },
  ];

  const autoCols = [
    { title: "时间", dataIndex: "created_at", key: "created_at", width: 165, render: (v) => <Text type="secondary" style={MONO}>{String(v || "—").slice(0, 19).replace("T", " ")}</Text> },
    { title: "机会来源", dataIndex: "source_kind", key: "source_kind", render: (v) => <Tag color="geekblue">{SOURCE_LABEL[v] || v}</Tag> },
    { title: "标的", dataIndex: "symbol", key: "symbol", render: (v) => <Text strong style={MONO}>{v}</Text> },
    { title: "市场", dataIndex: "market", key: "market", render: (v) => <Tag>{v}</Tag> },
    { title: "方向", dataIndex: "action", key: "action", render: (v) => <Tag color={v === "BUY" ? "green" : "red"}>{v === "BUY" ? "买入" : "卖出"}</Tag> },
    {
      title: "状态",
      dataIndex: "status",
      key: "status",
      render: (v) => {
        const meta = AUTO_STATUS_TAG[v] || { color: "default", text: v };
        return <Tag color={meta.color}>{meta.text}</Tag>;
      },
    },
    { title: "数量", dataIndex: "qty", key: "qty", align: "right", render: (v) => <Text style={MONO}>{v || "—"}</Text> },
    { title: "金额(CNY)", dataIndex: "notional_base", key: "notional_base", align: "right", render: (v) => <Text style={MONO}>{Number(v) > 0 ? moneyCny(v) : "—"}</Text> },
    { title: "订单号", dataIndex: "order_id", key: "order_id", render: (v) => <Text type="secondary" style={MONO}>{v || "—"}</Text> },
    { title: "说明 / 风控结论", dataIndex: "reason", key: "reason", ellipsis: true },
  ];

  const orderCols = [
    { title: "订单号", dataIndex: "order_id", key: "order_id", render: (v) => <Text style={MONO}>{v}</Text> },
    { title: "时间", dataIndex: "created_at", key: "created_at", width: 160, render: (v) => <Text type="secondary" style={MONO}>{String(v || "—").slice(0, 19).replace("T", " ")}</Text> },
    { title: "标的", dataIndex: "symbol", key: "symbol", render: (v) => <Text strong style={MONO}>{v}</Text> },
    { title: "方向", dataIndex: "side", key: "side", render: (v) => <Tag color={v === "BUY" ? "green" : "red"}>{v === "BUY" ? "买入" : "卖出"}</Tag> },
    { title: "类型", dataIndex: "order_type", key: "order_type", render: (v) => <Tag>{v}</Tag> },
    { title: "数量", dataIndex: "qty", key: "qty", align: "right", render: (v) => <Text style={MONO}>{v}</Text> },
    {
      title: "成交/限价",
      key: "px",
      align: "right",
      render: (_, r) => <Text style={MONO}>{`${fmt.num(r.fill_price ?? r.limit_price, 3)} ${r.currency}`}</Text>,
    },
    { title: "折合(CNY)", dataIndex: "notional_base", key: "notional_base", align: "right", render: (v) => <Text style={MONO}>{moneyCny(v)}</Text> },
    { title: "费用(CNY)", dataIndex: "fee_base", key: "fee_base", align: "right", render: (v) => <Text type="secondary" style={MONO}>{moneyCny(v)}</Text> },
    { title: "来源", dataIndex: "source_kind", key: "source_kind", render: (v) => <Tag>{SOURCE_LABEL[v] || v}</Tag> },
    {
      title: "状态",
      dataIndex: "status",
      key: "status",
      render: (v) => {
        const meta = ORDER_STATUS_TAG[v] || { color: "default", text: v };
        return <Tag color={meta.color}>{meta.text}</Tag>;
      },
    },
    {
      title: "操作",
      key: "ops",
      render: (_, r) =>
        r.status === "submitted" || r.status === "partial" ? (
          <Button
            size="small"
            danger
            disabled={anyBusy}
            loading={busy === `cancel-${r.order_id}`}
            onClick={() => handleCancelOrder(r.order_id)}
          >
            撤单
          </Button>
        ) : (
          <Text type="secondary">—</Text>
        ),
    },
  ];

  const fillCols = [
    { title: "成交号", dataIndex: "fill_id", key: "fill_id", render: (v) => <Text style={MONO}>{v}</Text> },
    { title: "时间", dataIndex: "created_at", key: "created_at", width: 160, render: (v) => <Text type="secondary" style={MONO}>{String(v || "—").slice(0, 19).replace("T", " ")}</Text> },
    { title: "标的", dataIndex: "symbol", key: "symbol", render: (v) => <Text strong style={MONO}>{v}</Text> },
    { title: "方向", dataIndex: "side", key: "side", render: (v) => <Tag color={v === "BUY" ? "green" : "red"}>{v === "BUY" ? "买入" : "卖出"}</Tag> },
    { title: "成交股数", dataIndex: "qty", key: "qty", align: "right", render: (v) => <Text style={MONO}>{v}</Text> },
    { title: "成交价", key: "p", align: "right", render: (_, r) => <Text style={MONO}>{`${fmt.num(r.price_local, 3)} ${r.currency}`}</Text> },
    { title: "汇率", dataIndex: "fx_rate", key: "fx_rate", align: "right", render: (v) => <Text type="secondary" style={MONO}>{fmt.num(v, 4)}</Text> },
    { title: "成交额(CNY)", dataIndex: "gross_base", key: "gross_base", align: "right", render: (v) => <Text style={MONO}>{moneyCny(v)}</Text> },
    { title: "费用(CNY)", dataIndex: "fee_base", key: "fee_base", align: "right", render: (v) => <Text type="secondary" style={MONO}>{moneyCny(v)}</Text> },
    {
      title: "已实现盈亏(CNY)",
      dataIndex: "realized_pnl_base",
      key: "realized_pnl_base",
      align: "right",
      render: (v) => <Text style={{ ...MONO, color: pnlColor(v) }}>{signedCny(v)}</Text>,
    },
  ];

  const ledgerCols = [
    { title: "时间", dataIndex: "created_at", key: "created_at", width: 165, render: (v) => <Text type="secondary" style={MONO}>{String(v || "—").slice(0, 19).replace("T", " ")}</Text> },
    { title: "事件", dataIndex: "event_type", key: "event_type", render: (v) => <Tag color={v === "SELL_CREDIT" ? "green" : v === "BUY_DEBIT" ? "volcano" : "blue"}>{v}</Tag> },
    { title: "标的", dataIndex: "symbol", key: "symbol", render: (v) => <Text style={MONO}>{v || "—"}</Text> },
    { title: "变动金额(CNY)", dataIndex: "amount_base", key: "amount_base", align: "right", render: (v) => <Text style={{ ...MONO, color: pnlColor(v) }}>{signedCny(v)}</Text> },
    { title: "变动后余额(CNY)", dataIndex: "balance_after_base", key: "balance_after_base", align: "right", render: (v) => <Text strong style={MONO}>{moneyCny(v)}</Text> },
    { title: "摘要", dataIndex: "note", key: "note" },
  ];

  return (
    <Space id="first-run-paper" direction="vertical" size={12} style={{ width: "100%" }}>
      {/* 页头：本地模拟盘状态 + 全机会自动交易开关 + 一键扫描 + 重置 */}
      <ProCard
        bordered
        loading={account.loading && !acct}
        title={
          <Space size={10} wrap>
            <Title level={5} style={{ margin: 0 }}>本地模拟交易与自动执行</Title>
            <Tag color="green">SQLite 持久化</Tag>
            <Tag color="blue">10 万 CNY 跨市场共享资金池</Tag>
          </Space>
        }
        extra={
          <Space size={12} wrap>
            <Space size={6}>
              <Text style={{ fontSize: 12 }}>全机会自动交易</Text>
              <Switch
                aria-label="全机会自动交易开关"
                checked={Boolean(acct?.auto_trade_enabled ?? true)}
                disabled={anyBusy}
                loading={busy === "toggle"}
                onChange={handleToggleAutoTrade}
              />
            </Space>
            <Button
              size="small"
              type="primary"
              disabled={anyBusy}
              loading={busy === "scan"}
              onClick={handleScanOpportunities}
            >
              扫描三市场机会并自动交易
            </Button>
            <Button size="small" danger disabled={anyBusy} onClick={() => setResetOpen(true)}>
              重置资金
            </Button>
            <Button size="small" disabled={anyBusy} onClick={refreshAll}>刷新</Button>
          </Space>
        }
      >
        <Alert
          type="info"
          showIcon
          style={{ marginBottom: 12 }}
          message="完全本地化模拟撮合（已移除富途下单与实盘切换）"
          description="港股（HKD）、美股（USD）、A 股（CNY）共享同一笔初始本金（默认 100,000 CNY），所有策略提案、Pi 单大脑结构化决策与多市场扫描信号在开启自动交易后将自动按风控护栏与幂等规则撮合执行。富途仅保留为只读行情数据源。"
        />

        {feedback ? (
          <Alert
            type={feedback.type}
            showIcon
            closable
            onClose={() => setFeedback(null)}
            message={feedback.text}
            style={{ marginBottom: 12 }}
          />
        ) : null}

        {/* KPI 6 卡 */}
        <Row gutter={[12, 12]}>
          <Col xs={12} sm={8} lg={4}>
            <Card size="small">
              <Statistic title="总资产 (CNY)" value={acct ? acct.total_equity_base : 0} precision={2} prefix="¥" valueStyle={{ ...MONO, fontSize: 18 }} />
              <Text type="secondary" style={{ fontSize: 11 }}>{`初始本金 ${moneyCny(acct?.initial_capital ?? 100000)}`}</Text>
            </Card>
          </Col>
          <Col xs={12} sm={8} lg={4}>
            <Card size="small">
              <Statistic title="可用共享现金" value={acct ? acct.available_cash_base : 0} precision={2} prefix="¥" valueStyle={{ ...MONO, fontSize: 18, color: C.blue }} />
              <Text type="secondary" style={{ fontSize: 11 }}>{`现金占比 ${fmt.num(acct?.cash_ratio_pct, 1)}% · 冻结 ${moneyCny(acct?.reserved_cash_base ?? 0)}`}</Text>
            </Card>
          </Col>
          <Col xs={12} sm={8} lg={4}>
            <Card size="small">
              <Statistic title="跨市场持仓市值" value={acct ? acct.market_value_base : 0} precision={2} prefix="¥" valueStyle={{ ...MONO, fontSize: 18 }} />
              <Text type="secondary" style={{ fontSize: 11 }}>{`总敞口 ${fmt.num(acct?.exposure_pct, 1)}% · ${acct?.counts?.positions ?? 0} 只持仓`}</Text>
            </Card>
          </Col>
          <Col xs={12} sm={8} lg={4}>
            <Card size="small">
              <Statistic
                title="浮动盈亏 (CNY)"
                value={acct ? acct.unrealized_pnl_base : 0}
                precision={2}
                prefix="¥"
                valueStyle={{ ...MONO, fontSize: 18, color: pnlColor(acct?.unrealized_pnl_base) }}
              />
              <Text type="secondary" style={{ fontSize: 11 }}>按最新盯市价与汇率折算</Text>
            </Card>
          </Col>
          <Col xs={12} sm={8} lg={4}>
            <Card size="small">
              <Statistic
                title="已实现盈亏 (CNY)"
                value={acct ? acct.realized_pnl_base : 0}
                precision={2}
                prefix="¥"
                valueStyle={{ ...MONO, fontSize: 18, color: pnlColor(acct?.realized_pnl_base) }}
              />
              <Text type="secondary" style={{ fontSize: 11 }}>{`累计费用 ${moneyCny(acct?.total_fees_base ?? 0)}`}</Text>
            </Card>
          </Col>
          <Col xs={12} sm={8} lg={4}>
            <Card size="small">
              <Statistic
                title="累计收益率"
                value={acct ? acct.total_return_pct : 0}
                precision={2}
                suffix="%"
                valueStyle={{ ...MONO, fontSize: 18, color: pnlColor(acct?.total_return_pct) }}
              />
              <Text type="secondary" style={{ fontSize: 11 }}>{`自动成交 ${acct?.counts?.auto_executed ?? 0} / 总成交 ${acct?.counts?.total_fills ?? 0}`}</Text>
            </Card>
          </Col>
        </Row>

        {/* 汇率诚实披露条 */}
        <Descriptions
          size="small"
          column={{ xs: 1, sm: 3 }}
          style={{ marginTop: 12 }}
          items={["CNY", "HKD", "USD"].map((curr) => {
            const info = fxRates[curr] || {};
            return {
              key: curr,
              label: `${curr} → CNY 汇率`,
              children: (
                <Space size={6} wrap>
                  <Text strong style={MONO}>{info.rate != null ? Number(info.rate).toFixed(4) : "—"}</Text>
                  <Tag color={info.is_fallback ? "warning" : "success"}>
                    {info.is_fallback ? "静态兜底参考" : (info.source || "实时")}
                  </Tag>
                  {info.as_of ? <Text type="secondary" style={{ fontSize: 11 }}>{String(info.as_of).slice(0, 19)}</Text> : null}
                </Space>
              ),
            };
          })}
        />
      </ProCard>

      {/* 跨市场敞口三卡 */}
      <Block title="跨市场资金分配">
        <Row gutter={[12, 12]}>
          {["SH", "HK", "US"].map((mk) => {
            const b = breakdown[mk] || {};
            const meta = MARKET_META[mk];
            return (
              <Col xs={24} md={8} key={mk}>
                <Card
                  size="small"
                  title={<Space size={8}><Tag color="blue">{mk}</Tag><Text strong>{meta.name}</Text></Space>}
                  extra={<Text type="secondary" style={{ fontSize: 11 }}>{meta.rule}</Text>}
                >
                  <Space size={24} wrap>
                    <Statistic title="持仓数" value={b.positions_count ?? 0} suffix="只" valueStyle={{ ...MONO, fontSize: 16 }} />
                    <Statistic title={`原币市值 (${meta.currency})`} value={b.market_value_local ?? 0} precision={2} valueStyle={{ ...MONO, fontSize: 16 }} />
                    <Statistic title="折合 CNY" value={b.market_value_base ?? 0} precision={2} prefix="¥" valueStyle={{ ...MONO, fontSize: 16 }} />
                    <Statistic title="敞口占比" value={b.exposure_pct ?? 0} precision={2} suffix="%" valueStyle={{ ...MONO, fontSize: 16 }} />
                  </Space>
                </Card>
              </Col>
            );
          })}
        </Row>
      </Block>

      {/* 本地模拟盘下单票据 */}
      <Block title="本地模拟盘下单">
        <ProCard
          title="本地模拟盘快速下单（共享 100,000 CNY 资金池）"
          bordered
          extra={<Text type="secondary" style={{ fontSize: 12 }}>{`当前导航市场：${market} · 全部市场均可跨币种直接下单`}</Text>}
        >
          <Space size={6} wrap style={{ marginBottom: 10 }}>
            <Text type="secondary" style={{ fontSize: 12 }}>快捷标的：</Text>
            {QUICK_SYMBOLS.map((q) => (
              <Button
                key={q.symbol}
                size="small"
                onClick={() => {
                  setSymbol(q.symbol);
                  setQty(q.qty);
                  setPrice(q.price);
                }}
              >
                {`${q.symbol} · ${q.label}`}
              </Button>
            ))}
          </Space>
          <Space size={10} wrap align="end">
            <div>
              <Text style={{ fontSize: 12 }}>标的代码</Text>
              <br />
              <Input
                size="small"
                aria-label="标的代码"
                style={{ width: 150 }}
                value={symbol}
                onChange={(e) => setSymbol(e.target.value)}
                placeholder="SH.601318 / HK.00700 / US.AAPL"
              />
            </div>
            <div>
              <Text style={{ fontSize: 12 }}>方向</Text>
              <br />
              <Select
                size="small"
                style={{ width: 100 }}
                value={side}
                onChange={setSide}
                options={[{ value: "BUY", label: "买入 BUY" }, { value: "SELL", label: "卖出 SELL" }]}
              />
            </div>
            <div>
              <Text style={{ fontSize: 12 }}>类型</Text>
              <br />
              <Select
                size="small"
                style={{ width: 115 }}
                value={orderType}
                onChange={setOrderType}
                options={[{ value: "MARKET", label: "市价 MARKET" }, { value: "LIMIT", label: "限价 LIMIT" }]}
              />
            </div>
            <div>
              <Text style={{ fontSize: 12 }}>数量 (股)</Text>
              <br />
              <InputNumber size="small" min={1} style={{ width: 110 }} value={qty} onChange={(v) => setQty(v ?? 1)} />
            </div>
            <div>
              <Text style={{ fontSize: 12 }}>价格 (原币种，市价可留空取行情)</Text>
              <br />
              <InputNumber size="small" min={0} step={0.5} style={{ width: 180 }} value={price} onChange={(v) => setPrice(v)} />
            </div>
            <div>
              <Text style={{ fontSize: 12 }}>备注</Text>
              <br />
              <Input size="small" style={{ width: 180 }} value={reason} onChange={(e) => setReason(e.target.value)} placeholder="可选下单说明" />
            </div>
            <Button
              type="primary"
              size="small"
              danger={side === "SELL"}
              disabled={anyBusy}
              loading={busy === "order"}
              onClick={handlePlaceOrder}
            >
              {side === "BUY" ? "提交买入" : "提交卖出"}
            </Button>
          </Space>
        </ProCard>
      </Block>

      {/* 五标签页响应式账本 */}
      <Block title="本地账本与自动交易日志">
        <ProCard
          bordered
          title="账本明细"
          extra={
            <Space size={8}>
              <Text type="secondary" style={{ fontSize: 12 }}>市场筛选：</Text>
              <Select
                size="small"
                style={{ width: 120 }}
                value={marketFilter}
                onChange={setMarketFilter}
                options={[
                  { value: "ALL", label: "全部三市场" },
                  { value: "SH", label: "A 股 SH/SZ" },
                  { value: "HK", label: "港股 HK" },
                  { value: "US", label: "美股 US" },
                ]}
              />
            </Space>
          }
        >
          <Tabs
            items={[
              {
                key: "positions",
                label: `跨市场持仓 (${positions.length})`,
                children: (
                  <div tabIndex={0} role="region" aria-label="跨市场持仓表" style={{ overflowX: "auto" }}>
                    <Table
                      size="small"
                      rowKey="symbol"
                      sticky
                      pagination={false}
                      scroll={{ x: 960 }}
                      columns={positionCols}
                      dataSource={positions}
                      locale={{ emptyText: <Empty description={noSourceText("持仓", "当前尚无本地模拟持仓，可手工下单或点击上方扫描三市场机会")} /> }}
                    />
                  </div>
                ),
              },
              {
                key: "auto",
                label: `自动交易审计 (${autoRows.length})`,
                children: (
                  <div tabIndex={0} role="region" aria-label="自动交易审计日志表" style={{ overflowX: "auto" }}>
                    <Table
                      size="small"
                      rowKey="id"
                      sticky
                      pagination={{ pageSize: 15 }}
                      scroll={{ x: 1050 }}
                      columns={autoCols}
                      dataSource={autoRows}
                      locale={{ emptyText: <Empty description={noSourceText("自动交易日志", "尚未触发自动交易机会")} /> }}
                    />
                  </div>
                ),
              },
              {
                key: "orders",
                label: `委托记录 (${orderRows.length})`,
                children: (
                  <div tabIndex={0} role="region" aria-label="委托记录表" style={{ overflowX: "auto" }}>
                    <Table
                      size="small"
                      rowKey="order_id"
                      sticky
                      pagination={{ pageSize: 15 }}
                      scroll={{ x: 1050 }}
                      columns={orderCols}
                      dataSource={orderRows}
                      locale={{ emptyText: <Empty description={noSourceText("委托记录", "当前尚无本地模拟委托")} /> }}
                    />
                  </div>
                ),
              },
              {
                key: "fills",
                label: `成交明细 (${fillRows.length})`,
                children: (
                  <div tabIndex={0} role="region" aria-label="成交明细表" style={{ overflowX: "auto" }}>
                    <Table
                      size="small"
                      rowKey="fill_id"
                      sticky
                      pagination={{ pageSize: 15 }}
                      scroll={{ x: 980 }}
                      columns={fillCols}
                      dataSource={fillRows}
                      locale={{ emptyText: <Empty description={noSourceText("成交明细", "当前尚无本地模拟成交")} /> }}
                    />
                  </div>
                ),
              },
              {
                key: "ledger",
                label: `资金流水 (${allLedger.length})`,
                children: (
                  <div tabIndex={0} role="region" aria-label="资金流水表" style={{ overflowX: "auto" }}>
                    <Table
                      size="small"
                      rowKey="id"
                      sticky
                      pagination={{ pageSize: 20 }}
                      scroll={{ x: 860 }}
                      columns={ledgerCols}
                      dataSource={allLedger}
                      locale={{ emptyText: <Empty description={noSourceText("资金流水", "当前尚无资金流水记录")} /> }}
                    />
                  </div>
                ),
              },
              {
                key: "oms",
                label: `OMS 风控快照 (${omsOrders.length})`,
                children: (
                  <Space direction="vertical" size={10} style={{ width: "100%" }}>
                    {current ? (
                      <ProCard size="small" bordered title={`风控阈值口径 · ${current.ticker || current.id}`}>
                        <Space direction="vertical" size={4} style={{ width: "100%" }}>
                          <Tooltip title={industryOfOrder.note || industryOfOrder.sourceLine}>
                            <Text strong style={{ fontSize: 12.5 }}>{industryOfOrder.text}</Text>
                          </Tooltip>
                          <Text type="secondary" style={{ fontSize: 12 }}>{industryOfOrder.sourceLine}</Text>
                          <Text type="secondary" style={{ fontSize: 12 }}>
                            {Number.isFinite(omsRes.value?.confirmation?.ttl_ms)
                              ? `确认窗口 TTL：${Math.round(omsRes.value.confirmation.ttl_ms / 1000)}s`
                              : "确认窗口 TTL：未取到 confirmation.ttl_ms"}
                          </Text>
                          {industryOfOrder.note ? (
                            <Text type="warning" style={{ fontSize: 12 }}>{industryOfOrder.note}</Text>
                          ) : null}
                        </Space>
                      </ProCard>
                    ) : null}
                    <div tabIndex={0} role="region" aria-label="OMS 风控快照表" style={{ overflowX: "auto" }}>
                      <Table
                        size="small"
                        rowKey="id"
                        sticky
                        pagination={{ pageSize: 10 }}
                        scroll={{ x: 820 }}
                        dataSource={omsOrders}
                        onRow={(row) => ({ onClick: () => setSelectedOmsId(row.id) })}
                        columns={[
                          { title: "订单 ID", dataIndex: "id", key: "id", width: 150, ellipsis: true },
                          { title: "标的", dataIndex: "ticker", key: "ticker", width: 120 },
                          { title: "阶段", dataIndex: "stage", key: "stage", width: 120, render: (v) => <Tag color={isBlockedStage(v) ? "error" : "default"}>{v || "—"}</Tag> },
                          { title: "金额", dataIndex: "value", key: "value", width: 120, align: "right", render: (v) => <span style={MONO}>{fmt.dash(v)}</span> },
                          { title: "行业暴露", key: "ind", width: 220, render: (_, r) => orderIndustryView(r).text },
                          { title: "更新时间", dataIndex: "updated_at", key: "updated_at", width: 170, render: (v) => fmt.stamp(v) },
                        ]}
                        locale={{ emptyText: <Empty description={noSourceText("OMS 风控快照", "当前无历史 OMS 记录")} /> }}
                      />
                    </div>
                  </Space>
                ),
              },
            ]}
          />
        </ProCard>
      </Block>

      <Modal
        open={resetOpen}
        title="确认重置本地模拟账户"
        okText="确认重置"
        cancelText="取消"
        okButtonProps={{ danger: true, loading: busy === "reset" }}
        cancelButtonProps={{ autoFocus: true }}
        onCancel={() => setResetOpen(false)}
        onOk={handleConfirmReset}
        destroyOnClose
      >
        <Paragraph style={{ fontSize: 13 }}>
          重置将清空当前所有本地持仓、委托、成交与自动交易日志，并将港/美/A 股共享资金池恢复为设定本金。
        </Paragraph>
        <Space size={8} align="center">
          <Text>初始资金 (CNY)：</Text>
          <InputNumber
            min={1000}
            max={100000000}
            step={10000}
            style={{ width: 180 }}
            value={resetCap}
            onChange={(v) => setResetCap(v ?? 100000)}
          />
        </Space>
      </Modal>
    </Space>
  );
}
