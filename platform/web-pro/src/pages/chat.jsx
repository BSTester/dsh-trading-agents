// V3 工作台「Agent 对话」独立页：全视口聊天布局（顶栏上下文 / 中间消息流 / 底部输入栏）。
// 对话走 POST /api/v3/brain/pi/chat 的 SSE 流（streamV3 统一带 Authorization: Bearer）；
// 用户与助手消息（含流式增量）一律经 Markdown 组件解析渲染，不拼 HTML 字符串。
import React from "react";
import {
  Alert, Button, Checkbox, Input, Select, Space, Tag, Typography,
} from "antd";
import { fmt, getV3, postV3, streamV3, useV3 } from "../services/api.js";
import { marketTicker, useMarket } from "../services/marketContext.jsx";
import { Markdown } from "../lib/markdown.jsx";

const { Text } = Typography;
const { TextArea } = Input;
const MONO = { fontVariantNumeric: "tabular-nums" };
const HISTORY_KEY = "pi_agent_chat_history_v1";

const QUICK_PROMPTS = [
  { key: "risk", label: "当前标的风险要点", text: "请结合当前标的，用 Markdown 列出核心风险要点、观察指标和需要回避的情形。" },
  { key: "table", label: "对比表格", text: "请用 Markdown 输出：一个二级标题、三条要点列表、一张对比表格，以及一段代码块。" },
  { key: "thesis", label: "多空对照", text: "请分别给出看多与看空的三条依据，并用表格对照关键假设与失效条件。" },
];

function readHashTicker() {
  try {
    const hash = window.location.hash || "";
    const query = hash.includes("?") ? hash.slice(hash.indexOf("?") + 1) : "";
    const ticker = new URLSearchParams(query).get("ticker");
    return ticker ? String(ticker).trim().toUpperCase() : "";
  } catch {
    return "";
  }
}

function loadHistory() {
  try {
    const raw = window.localStorage.getItem(HISTORY_KEY);
    const parsed = raw ? JSON.parse(raw) : [];
    return Array.isArray(parsed) ? parsed.filter((row) => row && typeof row === "object") : [];
  } catch {
    return [];
  }
}

function saveHistory(rows) {
  try {
    const durable = (rows || []).filter((row) => !row.streaming).slice(-80);
    window.localStorage.setItem(HISTORY_KEY, JSON.stringify(durable));
  } catch {
    /* localStorage 不可用时仅保留内存会话 */
  }
}

function isComposingEvent(event) {
  return Boolean(event.isComposing || event.nativeEvent?.isComposing || event.keyCode === 229);
}

export default function ChatPage() {
  const { market, label } = useMarket();
  const piStatus = useV3("brain/pi/status", { check_providers: "true" });
  const [ticker, setTicker] = React.useState(() => readHashTicker() || marketTicker(market));
  const [attachDossier, setAttachDossier] = React.useState(true);
  const [input, setInput] = React.useState("");
  const [history, setHistory] = React.useState(() => loadHistory());
  const [busy, setBusy] = React.useState(false);
  const [modelOptions, setModelOptions] = React.useState([]);
  const [modelBusy, setModelBusy] = React.useState(false);
  const abortRef = React.useRef(null);
  const streamRef = React.useRef(null);
  const stickToBottomRef = React.useRef(true);

  const status = piStatus.value && piStatus.value.ok ? piStatus.value : null;
  const liveCfg = status?.config || {};
  const readyProviders = Array.isArray(status?.ready_providers) ? status.ready_providers : [];
  const channelReady = Boolean(status?.brain_ready) || readyProviders.length > 0;

  React.useEffect(() => {
    const onHash = () => {
      const next = readHashTicker();
      if (next) setTicker(next);
    };
    window.addEventListener("hashchange", onHash);
    return () => window.removeEventListener("hashchange", onHash);
  }, []);

  React.useEffect(() => {
    if (!readHashTicker()) setTicker(marketTicker(market));
  }, [market]);

  React.useEffect(() => {
    saveHistory(history);
  }, [history]);

  React.useEffect(() => () => {
    abortRef.current?.abort();
  }, []);

  React.useEffect(() => {
    const pane = streamRef.current;
    if (!pane || !stickToBottomRef.current) return;
    pane.scrollTop = pane.scrollHeight;
  }, [history, busy]);

  const onStreamScroll = () => {
    const pane = streamRef.current;
    if (!pane) return;
    stickToBottomRef.current = pane.scrollHeight - pane.scrollTop - pane.clientHeight < 48;
  };

  const handleLoadModels = async () => {
    setModelBusy(true);
    try {
      const res = await getV3("brain/pi/models", {}, { refresh: true });
      if (res && res.ok && Array.isArray(res.models)) {
        setModelOptions(res.models.map((item) => {
          const id = typeof item === "string" ? item : (item.id || item.model || "");
          const provider = typeof item === "object" && item.provider ? `${item.provider} / ` : "";
          return { value: id, label: `${provider}${id}` };
        }).filter((item) => item.value));
      }
    } finally {
      setModelBusy(false);
    }
  };

  const handleModelChange = async (model) => {
    setModelBusy(true);
    try {
      await postV3("brain/pi/config", {
        adapter: liveCfg.adapter || "pi",
        provider: liveCfg.provider || "",
        model: model || "",
        thinking: liveCfg.thinking || "medium",
        default_depth: liveCfg.default_depth || "full",
      });
      piStatus.refresh();
    } finally {
      setModelBusy(false);
    }
  };

  const handleNewSession = async () => {
    abortRef.current?.abort();
    abortRef.current = null;
    setBusy(false);
    setHistory([]);
    setInput("");
    try {
      await postV3("brain/pi/chat", { action: "abort" });
    } catch {
      /* 中止失败不影响本地清空会话 */
    }
  };

  const handleAbort = async () => {
    abortRef.current?.abort();
    try {
      await postV3("brain/pi/chat", { action: "abort" });
    } catch {
      /* 服务端中止失败时前端仍停止读取流 */
    }
  };

  const handleSend = async (preset) => {
    const text = String(preset ?? input).trim();
    if (!text || busy) return;
    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;
    setBusy(true);
    stickToBottomRef.current = true;
    const msgId = `msg-${Date.now()}`;
    setHistory((prev) => [
      ...prev,
      { id: `${msgId}-u`, role: "user", text, at: new Date().toISOString() },
      { id: `${msgId}-a`, role: "assistant", text: "", tools: [], streaming: true, at: new Date().toISOString() },
    ]);
    setInput("");
    const patchAssistant = (updater) => {
      setHistory((prev) => prev.map((row) => (row.id === `${msgId}-a` ? updater(row) : row)));
    };
    try {
      const resp = await streamV3(
        "brain/pi/chat",
        {
          message: text,
          ticker: attachDossier ? ticker.trim() || undefined : undefined,
          depth: "quick",
          stream: true,
        },
        { signal: controller.signal },
      );
      const contentType = resp.headers.get("content-type") || "";
      if (!resp.ok || !contentType.includes("text/event-stream") || !resp.body) {
        const res = await resp.json().catch(() => ({ ok: false, error: { message: `HTTP ${resp.status}` } }));
        patchAssistant((row) => ({
          ...row,
          role: res && res.ok ? "assistant" : "error",
          text: res && res.ok ? (res.answer || "（无文本回复）") : (res?.error?.message || "对话调用失败"),
          streaming: false,
        }));
        return;
      }

      const reader = resp.body.getReader();
      const decoder = new TextDecoder("utf-8");
      let buf = "";
      const processChunks = (chunks) => {
        for (const chunk of chunks) {
          for (const line of chunk.replace(/\r\n/g, "\n").split("\n")) {
            if (!line.startsWith("data:")) continue;
            const raw = line.slice(5).trim();
            if (!raw) continue;
            let ev = null;
            try {
              ev = JSON.parse(raw);
            } catch {
              continue;
            }
            if (ev.type === "text_delta" && typeof ev.delta === "string") {
              patchAssistant((row) => ({ ...row, text: row.text + ev.delta }));
            } else if (ev.type === "tool_start" && ev.tool) {
              patchAssistant((row) => ({
                ...row,
                tools: [...(row.tools || []), { name: ev.tool, id: ev.toolCallId, done: false }],
              }));
            } else if (ev.type === "tool_end" && ev.toolCallId) {
              patchAssistant((row) => ({
                ...row,
                tools: (row.tools || []).map((tool) =>
                  tool.id === ev.toolCallId ? { ...tool, done: true, isError: Boolean(ev.isError) } : tool
                ),
              }));
            } else if (ev.type === "result") {
              if (ev.ok) {
                patchAssistant((row) => ({
                  ...row,
                  text: row.text || ev.answer || "（无文本回复）",
                  streaming: false,
                }));
              } else {
                patchAssistant((row) => ({
                  ...row,
                  role: "error",
                  text: ev.error?.message || "对话调用失败",
                  streaming: false,
                }));
              }
            }
          }
        }
      };
      while (true) {
        const { value, done } = await reader.read();
        if (done) break;
        buf += decoder.decode(value, { stream: true });
        const parts = buf.split("\n\n");
        buf = parts.pop() || "";
        processChunks(parts);
      }
      buf += decoder.decode();
      if (buf.trim()) processChunks([buf]);
      patchAssistant((row) => (row.streaming ? { ...row, streaming: false } : row));
    } catch (err) {
      if (err instanceof DOMException && err.name === "AbortError") {
        patchAssistant((row) => ({
          ...row,
          text: row.text || "（已中止生成）",
          streaming: false,
        }));
      } else {
        patchAssistant((row) => ({
          ...row,
          role: "error",
          text: String(err.message || err),
          streaming: false,
        }));
      }
    } finally {
      if (abortRef.current === controller) abortRef.current = null;
      setBusy(false);
    }
  };

  const onComposerKeyDown = (event) => {
    if (event.key !== "Enter" || event.shiftKey) return;
    if (isComposingEvent(event)) return;
    event.preventDefault();
    handleSend();
  };

  const onComposerSubmit = (event) => {
    event.preventDefault();
    handleSend();
  };

  return (
    <div id="first-run-chat" className="agent-chat-page">
      <div className="agent-chat-top">
        <Space size={8} wrap style={{ width: "100%", justifyContent: "space-between" }}>
          <Space size={8} wrap>
            <Text strong>Agent 对话</Text>
            <Tag color="blue">{`${label} ${market}`}</Tag>
            <Input
              size="small"
              aria-label="当前对话标的"
              style={{ width: 150, ...MONO }}
              value={ticker}
              onChange={(event) => setTicker(event.target.value.toUpperCase())}
              placeholder={marketTicker(market)}
            />
            <Checkbox checked={attachDossier} onChange={(event) => setAttachDossier(event.target.checked)}>
              附带证据包
            </Checkbox>
            <Tag color={channelReady ? "success" : "warning"}>
              {channelReady ? `${readyProviders.length || 1} 个渠道就绪` : (status?.installed ? "渠道未就绪" : "Pi 未安装")}
            </Tag>
            <Text type="secondary" style={{ fontSize: 12 }}>
              {liveCfg.provider || "自动"} / {liveCfg.model || "默认模型"}
            </Text>
          </Space>
          <Space size={8} wrap>
            <Select
              size="small"
              style={{ minWidth: 180 }}
              placeholder="切换模型"
              value={liveCfg.model || undefined}
              options={modelOptions}
              loading={modelBusy}
              onDropdownVisibleChange={(open) => { if (open && modelOptions.length === 0) handleLoadModels(); }}
              onChange={handleModelChange}
              allowClear
            />
            <Button size="small" onClick={handleLoadModels} loading={modelBusy}>加载模型</Button>
            <Button size="small" onClick={handleNewSession}>新建会话</Button>
            <Button size="small" danger ghost disabled={!busy} onClick={handleAbort}>中止</Button>
          </Space>
        </Space>
        {piStatus.error ? (
          <Alert style={{ marginTop: 8 }} type="warning" showIcon message={`渠道状态读取失败：${piStatus.error}`} />
        ) : null}
        {!piStatus.loading && status && !channelReady ? (
          <Alert
            style={{ marginTop: 8 }}
            type="warning"
            showIcon
            message="当前没有已登录的 AI 渠道"
            description={<span>请先到 <a href="#/settings">接入与授权</a> 完成 Pi 登录，成功后本页即可使用已授权渠道对话。</span>}
          />
        ) : null}
      </div>

      <div
        ref={streamRef}
        className="agent-chat-stream mwg-scroll-pane"
        role="log"
        aria-live="polite"
        aria-relevant="additions text"
        aria-busy={busy}
        onScroll={onStreamScroll}
      >
        {history.length === 0 ? (
          <Space direction="vertical" size={8} style={{ width: "100%", paddingTop: 24 }}>
            <Text type="secondary">向 Agent 提问后，回复会以 Markdown 排版显示在这里。Enter 发送，Shift+Enter 换行。</Text>
            <Text type="secondary" style={{ fontSize: 12 }}>
              当前标的 {ticker || marketTicker(market)} · 渠道 {channelReady ? "就绪" : "未就绪"} · 历史消息保存在本机浏览器
            </Text>
            <Text type="secondary" style={{ fontSize: 12 }}>
              对话可读取工作台全部数据（凭据只显示状态），并可执行本地模拟盘下单、撤单与自动交易开关；富途实盘与实盘模式仍不可用。
            </Text>
          </Space>
        ) : (
          <Space direction="vertical" size={12} style={{ width: "100%" }}>
            {history.map((item) => {
              const tone = item.role === "user" ? "user" : item.role === "error" ? "error" : "assistant";
              return (
                <div key={item.id} className={`agent-chat-bubble agent-chat-bubble-${tone}`}>
                  <Space size={6} wrap style={{ marginBottom: 6 }}>
                    <Tag color={item.role === "user" ? "blue" : item.role === "error" ? "error" : "green"}>
                      {item.role === "user" ? "我" : item.role === "error" ? "错误" : item.streaming ? "Agent（生成中…）" : "Agent"}
                    </Tag>
                    {(item.tools || []).map((tool, idx) => (
                      <Tag key={tool.id || idx} color={tool.isError ? "error" : tool.done ? "cyan" : "processing"}>
                        {tool.done ? "✓" : "…"} {tool.name}
                      </Tag>
                    ))}
                    <Text type="secondary" style={{ ...MONO, fontSize: 11 }}>{fmt.stamp(item.at)}</Text>
                  </Space>
                  <Markdown
                    compact
                    text={item.text}
                    emptyText={item.streaming ? "正在生成…" : "（无文本回复）"}
                  />
                </div>
              );
            })}
          </Space>
        )}
      </div>

      <div className="agent-chat-composer">
        <Space size={6} wrap style={{ marginBottom: 8 }}>
          {QUICK_PROMPTS.map((item) => (
            <Button key={item.key} size="small" htmlType="button" disabled={busy} onClick={() => handleSend(item.text)}>
              {item.label}
            </Button>
          ))}
          {busy ? <Text type="secondary">正在流式生成…</Text> : null}
        </Space>
        <form onSubmit={onComposerSubmit}>
          <label htmlFor="agent-chat-input" className="visually-hidden">输入研究问题</label>
          <Space.Compact style={{ width: "100%" }} align="end">
            <TextArea
              id="agent-chat-input"
              name="message"
              value={input}
              autoSize={{ minRows: 2, maxRows: 6 }}
              onChange={(event) => setInput(event.target.value)}
              onKeyDown={onComposerKeyDown}
              placeholder="输入研究问题，Enter 发送，Shift+Enter 换行"
            />
            <Button type="primary" htmlType="submit" disabled={busy || !input.trim()} loading={busy}>
              发送
            </Button>
          </Space.Compact>
        </form>
      </div>
    </div>
  );
}
