// V3 工作台（Ant Design Pro 版）外壳：菜单分组与设计稿一致（监控/研究/交易/系统），
// 页面按路由懒加载分包，支持 View Transitions 过渡、动态页面标题与无障碍焦点路由。
// 路由用 hash（#/<key>），因此不需要服务端 SPA 回退。
import React from "react";
import { flushSync } from "react-dom";
import { ProLayout } from "@ant-design/pro-components";
import { Badge, Button, Skeleton, Space, Tooltip, Typography } from "antd";
import { useV3 } from "./services/api.js";
import { MarketPicker, MarketProvider } from "./services/marketContext.jsx";
import FirstRunGuide, { useFirstRunGuide } from "./components/FirstRunGuide.jsx";
import { GUIDE_STEPS, scrollGuideAnchor } from "./lib/first-run-guide.js";

const OverviewPage = React.lazy(() => import("./pages/overview.jsx"));
const BrainPage = React.lazy(() => import("./pages/brain.jsx"));
const ChatPage = React.lazy(() => import("./pages/chat.jsx"));
const MarketPage = React.lazy(() => import("./pages/market.jsx"));
const StrategyPage = React.lazy(() => import("./pages/strategy.jsx"));
const ResearchPage = React.lazy(() => import("./pages/research.jsx"));
const RiskPage = React.lazy(() => import("./pages/risk.jsx"));
const ExecutionPage = React.lazy(() => import("./pages/execution.jsx"));
const GatewayPage = React.lazy(() => import("./pages/gateway.jsx"));
const ToolsPage = React.lazy(() => import("./pages/tools.jsx"));
const SettingsPage = React.lazy(() => import("./pages/settings.jsx"));

// 分组与顺序 = 设计稿左侧导航（/v3/*.html 的 .nav-group/.nav-cat）
const GROUPS = [
  { cat: "监控", items: [
    { key: "overview", name: "系统概览", element: <OverviewPage /> },
    { key: "brain", name: "决策大脑", element: <BrainPage /> },
    { key: "chat", name: "Agent 对话", element: <ChatPage /> },
  ] },
  { cat: "研究", items: [
    { key: "market", name: "行情与信号", element: <MarketPage /> },
    { key: "strategy", name: "策略与因子", element: <StrategyPage /> },
    { key: "research", name: "研究报告", element: <ResearchPage /> },
  ] },
  { cat: "交易", items: [
    { key: "risk", name: "风险监控", element: <RiskPage /> },
    { key: "execution", name: "执行与审批", element: <ExecutionPage /> },
  ] },
  { cat: "系统", items: [
    { key: "gateway", name: "网关与调度", element: <GatewayPage /> },
    { key: "tools", name: "工具域治理", element: <ToolsPage /> },
    { key: "settings", name: "接入与授权", element: <SettingsPage /> },
  ] },
];
const PAGES = GROUPS.flatMap((group) => group.items);

function currentKey() {
  return (window.location.hash.replace(/^#\/?/, "").split("?")[0]) || "overview";
}

function prefersReducedMotion() {
  return typeof window !== "undefined"
    && typeof window.matchMedia === "function"
    && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
}

/** 页头：统一市场切换 + 本地模拟盘状态与自动交易徽章 + 数据时点（改走轻量 /api/v3/paper/account，消除慢 overview 重复调用） */
function HeaderExtra({ onOpenGuide }) {
  const paperRes = useV3("paper/account", {});
  const paper = paperRes.value?.ok ? paperRes.value : null;
  const autoOn = paper ? Boolean(paper.auto_trade_enabled ?? paper.config?.auto_trade_enabled) : true;
  const equityText = paper && Number.isFinite(Number(paper.total_equity_base))
    ? `¥${Number(paper.total_equity_base).toLocaleString("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`
    : null;
  const stamp = paper?.as_of || paper?.fx_rates?.USD?.as_of || null;
  return (
    <Space size="middle">
      <Button size="small" onClick={onOpenGuide} aria-label="打开使用引导">
        使用引导
      </Button>
      <MarketPicker />
      <Tooltip title="已移除实盘切换与富途下单；港/美/A 股共享本地 100,000 CNY 模拟资金池">
        <Badge
          status={autoOn ? "processing" : "default"}
          text={`本地模拟盘 · ${autoOn ? "自动交易开" : "自动交易关"}${equityText ? ` · ${equityText}` : ""}`}
        />
      </Tooltip>
      <Typography.Text type="secondary" style={{ fontSize: 12, fontVariantNumeric: "tabular-nums" }}>
        {stamp ? `数据时点 ${String(stamp).replace("T", " ").slice(0, 19)}` : "数据时点 —"}
      </Typography.Text>
    </Space>
  );
}

export default function Shell() {
  const [key, setKey] = React.useState(currentKey());
  const activeKeyRef = React.useRef(key);
  const mainRef = React.useRef(null);
  const guide = useFirstRunGuide();

  const navigateTo = React.useCallback((nextKey, { updateHash = true } = {}) => {
    if (!PAGES.some((p) => p.key === nextKey)) return;
    if (nextKey === activeKeyRef.current) return;
    activeKeyRef.current = nextKey;
    if (updateHash && currentKey() !== nextKey) {
      window.location.hash = `#/${nextKey}`;
    }
    const focusMain = () => {
      mainRef.current?.focus({ preventScroll: true });
    };
    const canTransition = typeof document !== "undefined"
      && typeof document.startViewTransition === "function"
      && !prefersReducedMotion();

    if (!canTransition) {
      setKey(nextKey);
      queueMicrotask(focusMain);
      return;
    }
    try {
      const transition = document.startViewTransition(() => {
        flushSync(() => setKey(nextKey));
      });
      transition.finished.then(focusMain, focusMain);
    } catch {
      setKey(nextKey);
      queueMicrotask(focusMain);
    }
  }, []);

  React.useEffect(() => {
    const onHash = () => navigateTo(currentKey(), { updateHash: false });
    window.addEventListener("hashchange", onHash);
    return () => window.removeEventListener("hashchange", onHash);
  }, [navigateTo]);

  const page = PAGES.find((item) => item.key === key) ?? PAGES[0];

  React.useEffect(() => {
    document.title = `${page.name} · 量化决策平台 V3`;
  }, [page.name]);

  React.useEffect(() => {
    if (!guide.open) return undefined;
    const step = GUIDE_STEPS[guide.state.step];
    if (step?.page) navigateTo(step.page);
    return scrollGuideAnchor(step?.anchor);
  }, [guide.open, guide.state.step, navigateTo]);

  return (
    <MarketProvider>
      <a
        href="#main-content"
        className="skip-link visually-hidden"
        onClick={(event) => {
          event.preventDefault();
          mainRef.current?.focus();
        }}
      >
        跳转到主内容区
      </a>
      <ProLayout
        title="量化决策平台 V3 · 工作台"
        layout="mix"
        fixSiderbar
        route={{
          path: "/",
          routes: GROUPS.map((group) => ({
            path: `/${group.cat}`,
            name: group.cat,
            routes: group.items.map((item) => ({ path: `/${item.key}`, name: item.name })),
          })),
        }}
        location={{ pathname: `/${page.key}` }}
        menuItemRender={(item, dom) => {
          const target = String(item.path).replace(/^\//, "");
          const isCurrent = target === page.key;
          return (
            <a
              href={`#/${target}`}
              aria-current={isCurrent ? "page" : undefined}
              onClick={(event) => {
                event.preventDefault();
                navigateTo(target, { updateHash: true });
              }}
            >
              {dom}
            </a>
          );
        }}
        avatarProps={{ render: () => <HeaderExtra onOpenGuide={() => guide.openGuide(0)} /> }}
        footerRender={false}
      >
        <main
          id="main-content"
          ref={mainRef}
          tabIndex={-1}
          aria-label={page.name}
          className="mwg-main-content"
        >
          <React.Suspense fallback={<Skeleton active paragraph={{ rows: 8 }} style={{ padding: 16 }} />}>
            {page.element}
          </React.Suspense>
        </main>
      </ProLayout>
      <FirstRunGuide
        open={guide.open}
        step={guide.state.step}
        currentPage={page.key}
        onStepChange={guide.setStep}
        onNavigate={navigateTo}
        onSkip={() => guide.closeAs("skipped")}
        onFinish={() => guide.closeAs("done")}
      />
    </MarketProvider>
  );
}

export { PAGES, GROUPS, currentKey };
