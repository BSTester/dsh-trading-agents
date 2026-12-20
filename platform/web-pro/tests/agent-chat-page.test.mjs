// Agent 对话独立页契约：路由、导航、Markdown 渲染与安全转义、决策大脑跳转。
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { parseInline, parseMarkdown } from "../src/lib/markdown-core.js";

const HERE = dirname(fileURLToPath(import.meta.url));
const SRC = join(HERE, "..", "src");
const read = (rel) => readFileSync(join(SRC, rel), "utf8");

test("独立路由 #/chat 与侧边栏「Agent 对话」入口", () => {
  const app = read("app.jsx");
  assert.ok(app.includes('key: "chat"'), "app.jsx 缺少 chat 路由");
  assert.ok(app.includes('name: "Agent 对话"'), "app.jsx 缺少「Agent 对话」导航名");
  assert.ok(app.includes('import("./pages/chat.jsx")'), "app.jsx 未懒加载 pages/chat.jsx");
  assert.ok(app.includes('split("?")[0]'), "hash 路由未剥离查询串，#/chat?ticker= 会失效");
});

test("chat.jsx：全视口布局、SSE 对话、Markdown 渲染与防重入", () => {
  const chat = read("pages/chat.jsx");
  assert.ok(chat.includes("agent-chat-page"), "缺少全视口聊天布局 class");
  assert.ok(chat.includes("agent-chat-stream"), "缺少独立滚动消息流");
  assert.ok(chat.includes("agent-chat-composer"), "缺少底部输入栏");
  assert.ok(chat.includes('streamV3('), "对话未走 streamV3");
  assert.ok(chat.includes('"brain/pi/chat"'), "未调用 /api/v3/brain/pi/chat");
  assert.ok(chat.includes("<Markdown"), "消息未走 Markdown 组件");
  assert.ok(chat.includes("compact"), "对话 Markdown 未启用 compact");
  assert.ok(chat.includes("event.shiftKey"), "未区分 Shift+Enter 换行");
  assert.ok(chat.includes("isComposing"), "Enter 发送未做 IME 组合态保护");
  assert.ok(chat.includes("if (!text || busy) return"), "缺少发送防重入");
  assert.ok(chat.includes("readHashTicker"), "未读取 #/chat?ticker= 上下文");
  assert.ok(chat.includes("本地模拟盘"), "对话页未说明可执行本地模拟盘操作");
  assert.ok(chat.includes("凭据只显示状态"), "对话页未说明凭据只暴露状态");
  assert.ok(chat.includes('check_providers: "true"'), "对话页未探测真实渠道登录状态");
  assert.ok(!chat.includes("dangerouslySetInnerHTML"), "chat.jsx 不得拼接 HTML");
});

test("brain 工作台移除对话卡片，并提供带标的跳转", () => {
  const pi = read("components/PiBrainWorkbench.jsx");
  assert.ok(!pi.includes("交互追问"), "PiBrainWorkbench 仍保留对话卡片标题");
  assert.ok(!pi.includes("chatHistory"), "PiBrainWorkbench 仍保留对话历史状态");
  assert.ok(pi.includes("进入 Agent 对话继续追问"), "缺少进入独立对话页的跳转");
  assert.ok(pi.includes("#/chat?ticker="), "跳转未携带当前标的上下文");
  assert.ok(pi.includes("事后校准"), "决策大脑页应保留事后校准");
});

test("Markdown 渲染器：表格横向滚动、代码块、无 HTML 注入口", () => {
  const md = read("lib/markdown.jsx");
  assert.ok(md.includes("md-table-wrap"), "表格缺少横向滚动包裹");
  assert.ok(md.includes("CodeBlock"), "代码块未走独立渲染");
  assert.ok(md.includes("noopener noreferrer"), "外链缺少 rel 安全属性");
  assert.ok(!md.includes("dangerouslySetInnerHTML"), "markdown.jsx 不得使用 dangerouslySetInnerHTML");
  const blocks = parseMarkdown([
    "## 风险要点",
    "",
    "- 流动性",
    "- 估值",
    "",
    "| 维度 | 结论 |",
    "| --- | --- |",
    "| 量价 | 中性 |",
    "",
    "```js",
    "console.log(1)",
    "```",
    "",
    "> 观察成交额",
    "",
    "见 [说明](https://example.com) 与 [坏链](javascript:alert(1))",
    "",
    "<script>alert(1)</script>",
  ].join("\n"));
  assert.equal(blocks[0].type, "heading");
  assert.equal(blocks[1].type, "list");
  assert.equal(blocks[2].type, "table");
  assert.equal(blocks[3].type, "code");
  assert.equal(blocks[4].type, "quote");
  const linkPara = blocks.find((block) => block.type === "paragraph" && block.children?.some((node) => node.type === "link"));
  assert.ok(linkPara, "安全 https 链接应解析为 link 节点");
  const hrefs = [];
  const walk = (nodes) => {
    for (const node of nodes ?? []) {
      if (node?.type === "link") hrefs.push(node.href);
      if (node?.children) walk(node.children);
    }
  };
  for (const block of blocks) {
    walk(block.children);
    for (const item of block.items ?? []) walk(item.children);
    for (const cell of block.header ?? []) walk(cell);
    for (const row of block.rows ?? []) for (const cell of row) walk(cell);
  }
  assert.deepEqual(hrefs, ["https://example.com"]);
  const scriptPara = blocks.find((block) => block.type === "paragraph" && JSON.stringify(block).includes("<script>"));
  assert.ok(scriptPara, "原始 HTML 应按文本保留，供 React 转义渲染");
  const unsafe = parseInline("[x](javascript:alert(1))");
  assert.ok(unsafe.every((node) => node.type !== "link"), "javascript: 协议不得生成 link 节点");
});
