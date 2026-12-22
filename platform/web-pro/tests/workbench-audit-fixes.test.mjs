// 体检 10 项修复（P0-1 ~ P2-10）前端契约回归测试。
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const HERE = dirname(fileURLToPath(import.meta.url));
const SRC = join(HERE, "..", "src");
const read = (rel) => readFileSync(join(SRC, rel), "utf8");

test("P0-1 market.jsx：盘口降级错误按真实原因分流，不再硬编码 errcode=-9 与 A 股文案", () => {
  const src = read("pages/market.jsx");
  assert.ok(src.includes("function orderbookDegradeNote"), "缺少盘口错误分流函数 orderbookDegradeNote");
  assert.ok(!src.includes("富途原样返回 errcode=-9 realtime quote permission required"), "仍存在硬编码 errcode=-9 文案");
  assert.ok(!src.includes("A 股实时快照需在富途侧开通行情权限"), "仍存在硬编码 A 股市场文案");
});

test("P0-2 risk.jsx：提供全三市场共享 10 万组合（ALL）与单市场视角切换", () => {
  const src = read("pages/risk.jsx");
  assert.ok(src.includes('useState("ALL")'), "默认组合视角应支持 ALL");
  assert.ok(src.includes("全三市场共享 10 万组合"), "缺少全三市场共享组合选项");
  assert.ok(src.includes("market: riskMarket"), "risk/analytics 未绑定 riskMarket");
});

test("P0-3 settings.jsx：数据源链路首屏走缓存快返，仅手动触发 ?refresh=1 并发探测", () => {
  const src = read("pages/settings.jsx");
  assert.ok(src.includes('useV3("sources/status"'), "首屏未使用统一 useV3 读取缓存 sources/status");
  assert.ok(src.includes('getV3("sources/status", { refresh: "1" }'), "手动探测未传 refresh=1");
  assert.ok(!src.includes("function useReadV3"), "仍残留局部 useReadV3");
});

test("P0-4 api.js & pages/chat.jsx：SSE 对话走统一 streamV3 鉴权 helper", () => {
  const api = read("services/api.js");
  const chat = read("pages/chat.jsx");
  const pi = read("components/PiBrainWorkbench.jsx");
  assert.ok(api.includes("export function authHeaders"), "api.js 未导出 authHeaders");
  assert.ok(api.includes("export async function streamV3"), "api.js 未导出 streamV3");
  assert.ok(chat.includes("streamV3("), "chat.jsx 未使用 streamV3");
  assert.ok(!chat.includes('fetch("/api/v3/brain/pi/chat"'), "chat.jsx 仍裸调 fetch 缺少 Bearer 鉴权头");
  assert.ok(!pi.includes("streamV3("), "PiBrainWorkbench.jsx 仍内嵌对话流，应改走独立 #/chat 页");
});

test("P1-5 清理旧「待人工审批 / 研究侧不下单」文案与 settings 冗余请求，overview 升级 Section ⑥ 与千分位", () => {
  const overview = read("pages/overview.jsx");
  const brain = read("pages/brain.jsx");
  const settings = read("pages/settings.jsx");
  assert.ok(!overview.includes('title="待人工审批"'), "overview.jsx 仍保留旧「待人工审批」卡片");
  assert.ok(overview.includes("最近自动交易与在途模拟委托"), "overview.jsx 缺少升级后的 Section ⑥");
  assert.ok(!overview.includes("待人工审批，研究侧不下单"), "overview.jsx 仍残留旧文案");
  assert.ok(!overview.includes("¥${numOr(ov.paper_account."), "overview.jsx 金额仍未走 fmt.money 千分位");
  assert.ok(!brain.includes("待人工审批（研究侧不下单、不启用策略）"), "brain.jsx 仍残留旧文案");
  assert.ok(!settings.includes('useV3("metrics")'), "settings.jsx 仍残留未渲染的 metrics 请求");
  assert.ok(!settings.includes('useV3("oms/orders")'), "settings.jsx 仍残留未渲染的 oms/orders 请求");
  assert.ok(!settings.includes("进入人工审批队列"), "settings.jsx 仍残留旧审批队列文案");
});

test("P1-6 app.jsx：顶栏改调轻量 paper/account，消除慢 overview 重复调用", () => {
  const app = read("app.jsx");
  assert.ok(app.includes('useV3("paper/account"'), "app.jsx 顶栏未改走 paper/account");
  assert.ok(!app.includes('useV3("overview"'), "app.jsx 顶栏仍在重复调用慢 overview");
});

test("P1-7 execution.jsx：顶栏市场联动、表单前置校验与全局 busy 并发互斥保护", () => {
  const src = read("pages/execution.jsx");
  assert.ok(src.includes("const anyBusy = Boolean(busy)"), "缺少全局 anyBusy 并发互斥状态");
  assert.ok(src.includes("disabled={anyBusy}"), "交互按钮缺少 disabled={anyBusy} 保护");
  assert.ok(src.includes("A 股买入须为 100 股整数倍"), "缺少 A 股 100 股前置校验提示");
  assert.ok(src.includes("限价单（LIMIT）必须填写大于 0 的委托价格"), "缺少 LIMIT 价格前置校验");
  assert.ok(src.includes("setMarketFilter(market)"), "缺少顶栏市场切换联动");
});

test("P2-8 overview.jsx：5 张 KPI 改为 auto-fit 响应式网格", () => {
  const src = read("pages/overview.jsx");
  assert.ok(!src.includes("repeat(5, minmax(0, 1fr))"), "KPI 网格仍硬编码 5 列");
  assert.ok(src.includes("repeat(auto-fit, minmax(200px, 1fr))"), "KPI 网格未使用 auto-fit 响应式布局");
});

test("P2-9 api.js & market.jsx：统一 useV3 支持 enabled 开关并移除局部 useReadV3", () => {
  const api = read("services/api.js");
  const market = read("pages/market.jsx");
  assert.ok(api.includes("opts.enabled !== false"), "useV3 未实现 enabled 开关");
  assert.ok(!market.includes("function useReadV3"), "market.jsx 仍残留局部 useReadV3");
  assert.ok(market.includes('enabled: market === "SH"'), "market.jsx plates 未使用 useV3 enabled 开关");
});

test("P2-10 strategy.jsx：自动交易结果升级为结构化摘要卡并直链 #/execution", () => {
  const src = read("pages/strategy.jsx");
  assert.ok(src.includes("本轮自动交易执行摘要"), "strategy.jsx 缺少自动交易结构化摘要卡");
  assert.ok(src.includes('href="#/execution"'), "strategy.jsx 摘要卡缺少直链 #/execution");
});
