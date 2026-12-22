// 首次使用分步引导：步骤覆盖、可跳过/重开、不挡正常使用、不触发交易写操作。
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import {
  GUIDE_STEPS,
  GUIDE_STORAGE_KEY,
  clampStep,
  readGuideState,
  shouldAutoOpen,
  writeGuideState,
} from "../src/lib/first-run-guide.js";

const HERE = dirname(fileURLToPath(import.meta.url));
const SRC = join(HERE, "..", "src");
const read = (rel) => readFileSync(join(SRC, rel), "utf8");

function memoryStorage(initial = {}) {
  const data = { ...initial };
  return {
    getItem: (key) => (key in data ? data[key] : null),
    setItem: (key, value) => {
      data[key] = String(value);
    },
  };
}

test("引导覆盖打开软件、账户资金、行情、模拟盘、Pi 登录、对话", () => {
  assert.deepEqual(
    GUIDE_STEPS.map((step) => step.id),
    ["open", "account", "market", "paper", "pi", "chat"],
  );
  assert.deepEqual(
    GUIDE_STEPS.map((step) => step.page),
    ["overview", "overview", "market", "execution", "settings", "chat"],
  );
  for (const step of GUIDE_STEPS) {
    assert.ok(step.title && step.goal && step.pageName, `${step.id} 缺少标题或目标`);
    assert.ok(step.anchor && step.anchor.startsWith("first-run-"), `${step.id} 缺少页面定位锚点`);
    assert.ok(Array.isArray(step.lookFor) && step.lookFor.length >= 3, `${step.id} 缺少要看的信息`);
  }
  const text = GUIDE_STEPS.map((step) => [step.title, step.goal, step.note, ...step.lookFor].join("\n")).join("\n");
  assert.ok(text.includes("10 万"), "账户步骤未说明 10 万初始资金");
  assert.ok(text.includes("共用") || text.includes("共享"), "账户步骤未说明三市场共用资金");
  assert.ok(text.includes("自动交易"), "未说明自动交易结果去哪看");
  assert.ok(text.includes("Pi 登录"), "未说明 Pi 登录");
  assert.ok(!/示例|演示数据|mock/i.test(text), "引导文案出现非真实措辞");
});

test("首次打开自动出现；跳过或完成后不再自动弹出；重开回到第一步", () => {
  const storage = memoryStorage();
  assert.equal(shouldAutoOpen(readGuideState(storage)), true);

  writeGuideState(storage, { status: "skipped", step: 2 });
  assert.equal(readGuideState(storage).status, "skipped");
  assert.equal(shouldAutoOpen(readGuideState(storage)), false);

  writeGuideState(storage, { status: "done", step: 5 });
  assert.equal(shouldAutoOpen(readGuideState(storage)), false);

  writeGuideState(storage, { status: "pending", step: 0 });
  assert.equal(shouldAutoOpen(readGuideState(storage)), true);
  assert.equal(readGuideState(storage).step, 0);
  assert.equal(storage.getItem(GUIDE_STORAGE_KEY).includes("pending"), true);
});

test("步骤编号会被夹紧，损坏的本地记录回退为首次待引导", () => {
  assert.equal(clampStep(-3), 0);
  assert.equal(clampStep(99), GUIDE_STEPS.length - 1);
  const storage = memoryStorage({ [GUIDE_STORAGE_KEY]: "{not-json" });
  assert.deepEqual(readGuideState(storage), { status: "pending", step: 0 });
});

test("工作台接入引导：顶栏可重开，浮层不遮罩，不调用下单或策略接口", () => {
  const app = read("app.jsx");
  const panel = read("components/FirstRunGuide.jsx");
  const css = read("styles/modern-web.css");
  assert.ok(app.includes("FirstRunGuide"), "app.jsx 未挂载首次引导");
  assert.ok(app.includes("scrollGuideAnchor"), "引导未把对应区块滚到眼前");
  assert.ok(app.includes("使用引导"), "顶栏缺少重新打开引导的入口");
  assert.ok(read("pages/settings.jsx").includes('id="first-run-pi"'), "接入与授权页缺少 Pi 登录锚点");
  assert.ok(read("pages/overview.jsx").includes('id="first-run-account"'), "系统概览缺少账户资金锚点");
  assert.ok(app.includes("打开使用引导"), "重开按钮缺少无障碍名称");
  assert.ok(panel.includes('aria-modal="false"'), "引导不应做成阻断式模态框");
  assert.ok(panel.includes("跳过"), "引导缺少跳过");
  assert.ok(panel.includes("完成引导"), "引导缺少完成");
  assert.ok(panel.includes("去「"), "引导缺少前往对应页面");
  assert.ok(css.includes(".first-run-guide"), "缺少引导浮层样式");
  assert.ok(!css.includes("first-run-guide-mask"), "不应使用全页遮罩挡住操作");
  for (const source of [panel, read("lib/first-run-guide.js")]) {
    assert.ok(!/paper\/order|scan-opportunities|strategy\/run|postV3\(|postWb\(/.test(source), "引导代码不应触发交易或策略写操作");
  }
});
