// Pi 登录授权：设置页 / 决策大脑入口、密钥不回显、对话页探测真实就绪态。
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const HERE = dirname(fileURLToPath(import.meta.url));
const SRC = join(HERE, "..", "src");
const read = (rel) => readFileSync(join(SRC, rel), "utf8");

test("settings.jsx 提供 Pi 登录授权卡", () => {
  const src = read("pages/settings.jsx");
  assert.ok(src.includes("Pi 登录授权"), "设置页缺少 Pi 登录授权卡");
  assert.ok(src.includes("PiAuthPanel"), "设置页未挂载 PiAuthPanel");
});

test("PiAuthPanel 可查看状态、登录、完成授权、退出，且不回显密钥", () => {
  const src = read("components/PiAuthPanel.jsx");
  assert.ok(src.includes('getV3("brain/pi/auth"'), "未读取登录状态");
  assert.ok(src.includes('postV3("brain/pi/auth/login"'), "未提供发起登录");
  assert.ok(src.includes('postV3("brain/pi/auth/submit"'), "未提供完成授权");
  assert.ok(src.includes('postV3("brain/pi/auth/logout"'), "未提供退出登录");
  assert.ok(src.includes("打开授权页"), "OAuth 缺少可点击授权入口");
  assert.ok(src.includes('session.phase !== "cancelled"'), "取消后仍展示过期授权入口");
  assert.ok(src.includes("Input.Password"), "API Key 未使用密码框");
  assert.ok(src.includes('setDraft("")'), "提交后未清空输入");
  assert.ok(src.includes("页面不显示密钥或 token"), "未声明不回显密钥");
  assert.ok(!src.includes("credentials"), "面板不应请求 --credentials");
});

test("brain 渠道配置挂载同一登录面板", () => {
  const src = read("components/PiBrainWorkbench.jsx");
  assert.ok(src.includes("PiAuthPanel"), "决策大脑未挂载登录面板");
  assert.ok(!src.includes("请先在终端执行下方登录命令"), "仍要求用户去终端登录");
});

test("chat.jsx 探测真实渠道就绪，未登录时引导去设置页", () => {
  const src = read("pages/chat.jsx");
  assert.ok(src.includes('check_providers: "true"'), "对话页未探测真实登录状态");
  assert.ok(src.includes("#/settings"), "未登录时未引导到接入与授权页");
  assert.ok(src.includes("接入与授权"), "缺少设置页入口文案");
});
