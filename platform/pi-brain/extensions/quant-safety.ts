// Pi Brain 量化安全与证据聚合扩展（运行在 @earendil-works/pi-coding-agent 进程内）。
//
// 职责：
//   1. 硬拦截本地危险工具（bash/write/edit）、富途实盘下单、实盘模式与凭据写入；
//      本地模拟盘下单/撤单/开关/重置走平台 /mcp/chat，不在本扩展里拦截；
//   2. 注册只读量化工具 fetch_dossier / list_calibration 直连本地 FastAPI（默认 127.0.0.1:8397）；
//   3. 在每轮推理前注入单大脑证据优先纪律（无多 Agent 博弈）；
//   4. 压缩会话时要求保留标的、dossier_id、价格、as_of 与失效条件价。

import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";
import { Type } from "typebox";

const PLATFORM_BASE = (process.env.QUANT_PLATFORM_URL || "http://127.0.0.1:8397").replace(/\/+$/, "");
const PLATFORM_TOKEN = process.env.QUANT_PLATFORM_TOKEN || "";

const BLOCKED_EXACT = new Set([
  "bash",
  "write",
  "edit",
  "trade_place",
  "trade_modify",
  "trade_cancel",
  "plan_execute",
  "switch_mode",
  "confirm_decide",
  "rules_decide",
  "auto_pipeline",
  "openapi_config",
  "openapi_oauth",
  "v3_sdk_prompt",
  "v3_oms_sync",
]);

const BLOCKED_PREFIXES = [
  "trade_",
  "sim_trade_",
  "trading_",
  "confirm_",
  "rules_decide",
];

function normalizeToolName(raw: string): string {
  const stripped = String(raw || "").replace(/^mcp__[A-Za-z0-9_-]+__/, "");
  return stripped.toLowerCase().replace(/[-\s.]/g, "_");
}

function isBlockedTool(rawName: string): string | null {
  const norm = normalizeToolName(rawName);
  if (BLOCKED_EXACT.has(norm)) {
    return `工具 ${rawName} 已被量化大脑安全边界禁止（不得执行本地命令、改文件、富途实盘下单或切换实盘模式）。`;
  }
  for (const prefix of BLOCKED_PREFIXES) {
    if (norm.startsWith(prefix)) {
      return `工具 ${rawName} 匹配禁止前缀 ${prefix}：富途实盘交易与审批写操作仍被禁止；本地模拟盘请用 v3_paper_*。`;
    }
  }
  return null;
}

async function fetchJson(path: string): Promise<unknown> {
  const headers: Record<string, string> = { accept: "application/json" };
  if (PLATFORM_TOKEN) {
    headers.authorization = `Bearer ${PLATFORM_TOKEN}`;
  }
  const resp = await fetch(`${PLATFORM_BASE}${path}`, { headers });
  const text = await resp.text();
  try {
    return JSON.parse(text);
  } catch {
    return { ok: false, error: { code: "platform/bad-json", message: text.slice(0, 300) } };
  }
}

export default function quantSafetyExtension(pi: ExtensionAPI) {
  // 1. 单调硬闸门：任何被禁工具在执行前拦截
  pi.on("tool_call", async (event) => {
    const reason = isBlockedTool(event.toolName);
    if (reason) {
      return { block: true, reason };
    }
    return undefined;
  });

  // 2. 每轮开始前强化单大脑与数据诚实边界
  pi.on("before_agent_start", async (event) => {
    const guard = [
      "[量化单大脑边界]",
      "- 禁止多 Agent 角色扮演与多空/风控辩论，直接基于全维证据包做统一综合研判与反向证伪。",
      "- 任何数值必须引用工具返回并附 source 与 as_of；缺失维度如实标缺失，禁止估算补全。",
      "- 可以读取工作台全部数据（凭据只看状态，不索取密钥），并按用户要求执行本地模拟盘下单、撤单、自动交易开关、重置账户、策略运行、发布研报、改 Pi 配置与校准登记。",
      "- 严禁富途实盘下单、切换实盘模式、写入或清除凭据；模拟盘操作必须走 v3_paper_* 并遵守平台风控与审计。",
    ].join("\n");
    const base = event.systemPrompt || "";
    if (!base.includes("[量化单大脑边界]")) {
      return { systemPrompt: `${base}\n\n${guard}`.trim() };
    }
    return undefined;
  });

  // 3. 注册只读全维证据包工具（直接消费平台 8 维并发聚合端点）
  pi.registerTool({
    name: "fetch_dossier",
    label: "拉取全维证据包（8维）",
    description:
      "并发拉取标的的 8 大维度实时与历史证据（行情、资金、基本面、量化/ML、宏观事件、新闻情绪与33类事件、账户风控、历史校准），同时返回覆盖率 coverage 与跨维度冲突清单 conflict_matrix。",
    parameters: Type.Object({
      ticker: Type.String({ description: "标的代码，如 SH.600519、HK.00700、US.AAPL" }),
      market: Type.Optional(Type.String({ description: "市场代码 SH / HK / US（可选，默认按标的自动识别）" })),
      depth: Type.Optional(Type.Union([Type.Literal("quick"), Type.Literal("full")], {
        description: "采集深度：quick（快路径）或 full（全量含 ML/宏观/实时报价，默认 full）",
      })),
    }),
    async execute(_toolCallId, params) {
      const q = new URLSearchParams();
      q.set("ticker", params.ticker);
      if (params.market) q.set("market", params.market);
      q.set("depth", params.depth || "full");
      const data = await fetchJson(`/api/v3/dossier?${q.toString()}`);
      return {
        content: [{ type: "text", text: JSON.stringify(data, null, 2) }],
        details: { ticker: params.ticker, depth: params.depth || "full" },
      };
    },
  });

  // 4. 注册只读历史校准查询工具
  pi.registerTool({
    name: "list_calibration",
    label: "查询历史决策校准",
    description: "查询标的或市场的历史研判记录及 T+5 / T+20 实际走势回填胜率与失效条件命中统计。",
    parameters: Type.Object({
      ticker: Type.Optional(Type.String({ description: "按标的过滤（可选）" })),
      market: Type.Optional(Type.String({ description: "按市场过滤 SH / HK / US（可选）" })),
      limit: Type.Optional(Type.Number({ description: "返回条数上限（默认 20）" })),
    }),
    async execute(_toolCallId, params) {
      const q = new URLSearchParams();
      if (params.ticker) q.set("ticker", params.ticker);
      if (params.market) q.set("market", params.market);
      if (params.limit) q.set("limit", String(params.limit));
      const data = await fetchJson(`/api/v3/calibration?${q.toString()}`);
      return {
        content: [{ type: "text", text: JSON.stringify(data, null, 2) }],
        details: { ticker: params.ticker || null },
      };
    },
  });
}
