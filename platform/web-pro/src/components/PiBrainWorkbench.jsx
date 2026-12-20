// Pi 单大脑全维量化综合分析工作台（8 维证据包 + 确定性冲突矩阵 + Pi 单大脑 + 事后校准）。
// 写动作仅由人工点击触发（绝不在 useEffect 里自动发写请求）；取不到的数据如实标注，绝不虚构。
import React from "react";
import {
  Alert,
  App,
  AutoComplete,
  Badge,
  Button,
  Checkbox,
  Col,
  Collapse,
  Descriptions,
  Divider,
  Empty,
  Input,
  Progress,
  Row,
  Segmented,
  Select,
  Space,
  Statistic,
  Table,
  Tag,
  Tooltip,
  Typography,
} from "antd";
import { ProCard } from "@ant-design/pro-components";
import { fmt, getV3, noSourceText, postV3, useV3 } from "../services/api.js";
import { useMarket, marketTicker } from "../services/marketContext.jsx";
import { Markdown } from "../lib/markdown.jsx";

const { Text, Paragraph } = Typography;
const MONO = { fontVariantNumeric: "tabular-nums" };

const DIMENSION_META = [
  { key: "market", title: "1. 行情量价" },
  { key: "capital", title: "2. 资金流向" },
  { key: "fundamentals", title: "3. 财务基本面" },
  { key: "quant", title: "4. 量化因子与ML" },
  { key: "macro_events", title: "5. 宏观与日历" },
  { key: "news_sentiment", title: "6. 新闻情绪与事件" },
  { key: "account_risk", title: "7. 账户与风控" },
  { key: "history_calibration", title: "8. 历史校准" },
];

const THINKING_OPTIONS = [
  { value: "off", label: "off（关闭）" },
  { value: "minimal", label: "minimal" },
  { value: "low", label: "low" },
  { value: "medium", label: "medium（推荐）" },
  { value: "high", label: "high（深度推理）" },
  { value: "xhigh", label: "xhigh" },
  { value: "max", label: "max" },
];

const RATING_CN = {
  Buy: "买入",
  Overweight: "增持",
  Hold: "持有",
  Underweight: "减持",
  Sell: "卖出",
};

function statusTag(status) {
  if (status === "ok") return <Tag color="success">完整</Tag>;
  if (status === "degraded") return <Tag color="warning">部分降级</Tag>;
  return <Tag color="error">缺失</Tag>;
}

function severityColor(sev) {
  if (sev === "high") return "error";
  if (sev === "warn") return "warning";
  return "info";
}

function capTag(cap) {
  if (cap === "high") return <Tag color="success">置信上限：高</Tag>;
  if (cap === "medium") return <Tag color="warning">置信上限：中</Tag>;
  return <Tag color="error">置信上限：低（关键维缺失）</Tag>;
}

export default function PiBrainWorkbench() {
  const { market, label } = useMarket();
  const { message } = App.useApp();

  // 初始只读拉取：Pi 状态（先快速拉取列表，不阻塞）+ 历史校准 + 已落盘证据包
  const piStatus = useV3("brain/pi/status", { check_providers: "false" });
  const calibration = useV3("calibration", { market, limit: 30 }, [market]);
  const dossiers = useV3("dossiers", { market, limit: 10 }, [market]);

  const [probedStatus, setProbedStatus] = React.useState(null);
  const [probing, setProbing] = React.useState(false);

  // 挂载后静默探测一次真实渠道就绪态，避免已配置密钥时仍显示「未登录」
  React.useEffect(() => {
    let active = true;
    const controller = new AbortController();
    setProbing(true);
    getV3("brain/pi/status", { check_providers: "true" }, { signal: controller.signal })
      .then((res) => {
        if (active && res && res.ok) setProbedStatus(res);
      })
      .catch(() => {})
      .finally(() => {
        if (active) setProbing(false);
      });
    return () => {
      active = false;
      controller.abort();
    };
  }, []);

  const [ticker, setTicker] = React.useState(() => marketTicker(market));
  const [depth, setDepth] = React.useState("full");
  const [question, setQuestion] = React.useState("");
  const [recordCal, setRecordCal] = React.useState(false);

  const [busyMode, setBusyMode] = React.useState(null); // "dossier" | "analyze" | "chat" | "config" | "eval" | "publish" | "models"
  const [activeDossier, setActiveDossier] = React.useState(null);
  const [analysisResult, setAnalysisResult] = React.useState(null);
  const [publishedReport, setPublishedReport] = React.useState(null);
  const [publishRating, setPublishRating] = React.useState("Hold");

  const [modelOptions, setModelOptions] = React.useState([]);

  const [chatInput, setChatInput] = React.useState("");
  const [attachDossier, setAttachDossier] = React.useState(true);
  const [chatHistory, setChatHistory] = React.useState([]);
  const chatAbortRef = React.useRef(null);

  React.useEffect(() => () => {
    chatAbortRef.current?.abort();
  }, []);

  // 配置编辑态
  const [cfgDraft, setCfgDraft] = React.useState(null);

  // 切换市场时同步默认标的
  React.useEffect(() => {
    setTicker(marketTicker(market));
  }, [market]);

  const st = probedStatus || (piStatus.value && piStatus.value.ok ? piStatus.value : null);
  const providers = Array.isArray(st?.providers) ? st.providers : [];
  const readyProviders = Array.isArray(st?.ready_providers) ? st.ready_providers : [];
  const liveCfg = st?.config || {};

  React.useEffect(() => {
    if (liveCfg && Object.keys(liveCfg).length > 0 && !cfgDraft) {
      setCfgDraft({
        adapter: liveCfg.adapter || "pi",
        provider: liveCfg.provider || "",
        model: liveCfg.model || "",
        thinking: liveCfg.thinking || "medium",
        default_depth: liveCfg.default_depth || "full",
      });
    }
  }, [liveCfg, cfgDraft]);

  const handleProbeProviders = async () => {
    setProbing(true);
    try {
      const res = await getV3("brain/pi/status", { check_providers: "true" }, { refresh: true });
      if (res && res.ok) {
        setProbedStatus(res);
        message.success(`已就绪 ${(res.ready_providers || []).length} 个 AI 渠道`);
      } else {
        message.error(res?.error?.message || "渠道探测失败");
      }
    } catch (err) {
      message.error(String(err.message || err));
    } finally {
      setProbing(false);
    }
  };

  const handleLoadModels = async () => {
    setBusyMode("models");
    try {
      const res = await getV3("brain/pi/models", {}, { refresh: true });
      if (res && res.ok && Array.isArray(res.models)) {
        const opts = res.models.map((m) => {
          const id = typeof m === "string" ? m : (m.id || m.model || "");
          const prov = typeof m === "object" && m.provider ? `${m.provider} / ` : "";
          const labelText = typeof m === "object" && m.name && m.name !== id ? `${prov}${id} (${m.name})` : `${prov}${id}`;
          return { value: id, label: labelText, provider: typeof m === "object" ? m.provider : "" };
        }).filter((o) => o.value);
        setModelOptions(opts);
        if (opts.length > 0) {
          message.success(`已拉取 ${opts.length} 个可用模型`);
        } else {
          message.info("当前尚未登录任何 AI 订阅或 API（可用模型 0 个），请先在终端执行下方登录命令如 pi auth login openai");
        }
      } else {
        message.warning(res?.error?.message || "拉取模型列表失败");
      }
    } catch (err) {
      message.error(String(err.message || err));
    } finally {
      setBusyMode(null);
    }
  };

  const handlePublishReport = async () => {
    const md = analysisResult?.analysis?.markdown || "";
    const targetTicker = activeDossier?.ticker || ticker.trim();
    if (!md.trim() || !targetTicker) {
      message.warning("请先生成分析内容");
      return;
    }
    setBusyMode("publish");
    try {
      const chosenRating = analysisResult?.structured_decision?.rating || publishRating || "Hold";
      const res = await postV3("brain/pi/publish", {
        ticker: targetTicker,
        rating: chosenRating,
        report: md,
        dossier_id: activeDossier?.dossier_id || undefined,
      });
      if (res && res.ok) {
        setPublishedReport(res);
        message.success(`已发布 ${targetTicker} 正式研报到研究报告页`);
      } else {
        message.error(res?.error?.message || "发布研报失败");
      }
    } catch (err) {
      message.error(String(err.message || err));
    } finally {
      setBusyMode(null);
    }
  };

  const handleSaveConfig = async () => {
    if (!cfgDraft) return;
    setBusyMode("config");
    try {
      const res = await postV3("brain/pi/config", cfgDraft);
      if (res && res.ok) {
        message.success("配置已保存");
        piStatus.refresh();
      } else {
        message.error(res?.error?.message || "保存配置失败");
      }
    } catch (err) {
      message.error(String(err.message || err));
    } finally {
      setBusyMode(null);
    }
  };

  const handleFetchDossier = async () => {
    const target = String(ticker || "").trim();
    if (!target) {
      message.warning("请先输入标的代码");
      return;
    }
    setBusyMode("dossier");
    try {
      const res = await getV3("dossier", { ticker: target, market, depth, save: "true" }, { refresh: true });
      if (res && res.ok) {
        setActiveDossier(res);
        dossiers.refresh();
        message.success(`已采集 ${res.ticker} 证据包（完整度 ${Math.round((res.coverage?.score || 0) * 100)}%）`);
      } else {
        message.error(res?.error?.message || "采集证据包失败");
      }
    } catch (err) {
      message.error(String(err.message || err));
    } finally {
      setBusyMode(null);
    }
  };

  const handleAnalyze = async () => {
    const target = String(ticker || "").trim();
    if (!target) {
      message.warning("请先输入标的代码");
      return;
    }
    setBusyMode("analyze");
    try {
      const res = await postV3("brain/pi/analyze", {
        ticker: target,
        market,
        depth,
        question: question.trim() || undefined,
        record_calibration: recordCal,
      });
      if (res && res.ok) {
        if (res.dossier) setActiveDossier(res.dossier);
        setAnalysisResult(res);
        setPublishedReport(null);
        if (res.structured_decision?.rating) {
          setPublishRating(res.structured_decision.rating);
        }
        dossiers.refresh();
        calibration.refresh();
        if (res.brain_ready && res.mode === "full_synthesis") {
          message.success(`综合分析完成（${res.dossier?.ticker || target}）`);
        } else {
          message.info("已采集证据包；登录 AI 渠道后可生成研判");
        }
      } else {
        message.error(res?.error?.message || "分析请求失败");
      }
    } catch (err) {
      message.error(String(err.message || err));
    } finally {
      setBusyMode(null);
    }
  };

  const handleChatSend = async () => {
    const text = chatInput.trim();
    if (!text) return;
    chatAbortRef.current?.abort();
    const controller = new AbortController();
    chatAbortRef.current = controller;
    setBusyMode("chat");
    const msgId = `msg-${Date.now()}`;
    setChatHistory((prev) => [
      ...prev,
      { id: `${msgId}-u`, role: "user", text, at: new Date().toISOString() },
      { id: `${msgId}-a`, role: "assistant", text: "", tools: [], streaming: true, at: new Date().toISOString() },
    ]);
    setChatInput("");
    const patchAssistant = (updater) => {
      setChatHistory((prev) => prev.map((row) => (row.id === `${msgId}-a` ? updater(row) : row)));
    };
    try {
      const resp = await fetch("/api/v3/brain/pi/chat", {
        method: "POST",
        headers: { "Content-Type": "application/json", Accept: "text/event-stream" },
        signal: controller.signal,
        body: JSON.stringify({
          message: text,
          ticker: attachDossier ? ticker.trim() || undefined : undefined,
          depth: "quick",
          stream: true,
        }),
      });
      const ct = resp.headers.get("content-type") || "";
      if (!resp.ok || !ct.includes("text/event-stream") || !resp.body) {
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
          for (const line of chunk.split("\n")) {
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
                tools: (row.tools || []).map((t) =>
                  t.id === ev.toolCallId ? { ...t, done: true, isError: Boolean(ev.isError) } : t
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
      if (chatAbortRef.current === controller) {
        chatAbortRef.current = null;
      }
      setBusyMode(null);
    }
  };

  const handleChatKeyDown = (event) => {
    if (event.key !== "Enter") return;
    // 中文 / 日文 / 韩文 IME 候选确认期绝不误触发送（含 Safari keyCode === 229 回退）
    if (event.nativeEvent?.isComposing || event.keyCode === 229) {
      return;
    }
    event.preventDefault();
    handleChatSend();
  };

  const handleAbortChat = async () => {
    chatAbortRef.current?.abort();
    try {
      await postV3("brain/pi/chat", { action: "abort" });
      message.info("已中止生成");
    } catch (err) {
      message.error(String(err.message || err));
    }
  };

  const handleEvaluateCalibration = async () => {
    setBusyMode("eval");
    try {
      const res = await postV3("calibration/evaluate", {});
      if (res && res.ok) {
        message.success(`事后校准回填完成：检查 ${res.checked} 条，更新 ${res.updated} 条`);
        calibration.refresh();
      } else {
        message.error(res?.error?.message || "回填校准失败");
      }
    } catch (err) {
      message.error(String(err.message || err));
    } finally {
      setBusyMode(null);
    }
  };

  const handleCopyCmd = (cmd) => {
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(cmd).catch(() => {});
      }
      message.success(`已复制命令：${cmd}`);
    } catch {
      message.info(cmd);
    }
  };

  const calSummary = calibration.value && calibration.value.ok ? calibration.value.summary : null;
  const calItems = (calibration.value && calibration.value.ok && Array.isArray(calibration.value.items))
    ? calibration.value.items
    : [];

  const cov = activeDossier?.coverage || null;
  const conflicts = Array.isArray(activeDossier?.conflict_matrix) ? activeDossier.conflict_matrix : [];
  const dims = activeDossier?.dimensions || {};

  return (
    <Space direction="vertical" size={12} style={{ width: "100%" }}>
      {/* 1. Pi 量化分析引擎 */}
      <ProCard
        bordered
        title={
          <Space size={8} wrap>
            <span>量化综合分析</span>
            <Tag color={st?.installed ? "processing" : "error"}>
              {st?.installed ? `v${st.version || "?"}` : "未安装"}
            </Tag>
            <Tag color={readyProviders.length > 0 ? "success" : (probing && !probedStatus ? "default" : "warning")}>
              {readyProviders.length > 0
                ? `${readyProviders.length} 个渠道就绪`
                : (probing && !probedStatus ? "探测中…" : "未登录")}
            </Tag>
          </Space>
        }
        extra={
          <Button size="small" loading={probing} onClick={handleProbeProviders}>
            探测渠道
          </Button>
        }
      >
        <Space direction="vertical" size={10} style={{ width: "100%" }}>
          {/* 分析触发栏 */}
          <Space size={8} wrap style={{ width: "100%" }}>
            <Input
              style={{ width: 170, ...MONO }}
              value={ticker}
              onChange={(e) => setTicker(e.target.value)}
              placeholder="如 SH.600519"
              addonBefore="标的"
            />
            <Segmented
              value={depth}
              onChange={setDepth}
              options={[
                { label: "完整分析", value: "full" },
                { label: "快速分析", value: "quick" },
              ]}
            />
            <Input
              style={{ width: 240 }}
              value={question}
              onChange={(e) => setQuestion(e.target.value)}
              placeholder="可选追问"
            />
            <Checkbox checked={recordCal} onChange={(e) => setRecordCal(e.target.checked)}>
              写入事后校准
            </Checkbox>
            <Button
              loading={busyMode === "dossier"}
              disabled={Boolean(busyMode && busyMode !== "dossier")}
              onClick={handleFetchDossier}
            >
              采集证据包
            </Button>
            <Button
              type="primary"
              loading={busyMode === "analyze"}
              disabled={Boolean(busyMode && busyMode !== "analyze")}
              onClick={handleAnalyze}
            >
              开始分析
            </Button>
          </Space>

          {/* 可折叠：AI 渠道与模型配置 */}
          <Collapse
            size="small"
            items={[
              {
                key: "providers",
                label: (
                  <Space size={8}>
                    <span>AI 渠道与模型配置</span>
                    <Text type="secondary" style={{ fontSize: 11 }}>
                      {liveCfg.provider || "自动"} / {liveCfg.model || "默认"} · {liveCfg.thinking || "medium"}
                    </Text>
                  </Space>
                ),
                children: (
                  <Space direction="vertical" size={12} style={{ width: "100%" }}>
                    <Space size={8} wrap>
                      <Select
                        size="small"
                        style={{ width: 140 }}
                        value={cfgDraft?.adapter || "pi"}
                        onChange={(v) => setCfgDraft((p) => ({ ...(p || {}), adapter: v }))}
                        options={[
                          { value: "pi", label: "Pi" },
                          { value: "claude-code", label: "Claude Code" },
                        ]}
                      />
                      <Select
                        size="small"
                        style={{ width: 190 }}
                        allowClear
                        placeholder="Provider（留空自动）"
                        value={cfgDraft?.provider || undefined}
                        onChange={(v) => setCfgDraft((p) => ({ ...(p || {}), provider: v || "" }))}
                        options={providers.map((p) => ({ value: p.id, label: `${p.id} · ${p.label.slice(0, 14)}` }))}
                      />
                      <AutoComplete
                        size="small"
                        style={{ width: 220 }}
                        placeholder="模型 ID（可点右侧加载）"
                        value={cfgDraft?.model || ""}
                        options={modelOptions}
                        filterOption={(input, opt) =>
                          String(opt?.label || opt?.value || "").toLowerCase().includes(String(input || "").toLowerCase())
                        }
                        onChange={(v) => setCfgDraft((p) => ({ ...(p || {}), model: v || "" }))}
                        onSelect={(v, opt) =>
                          setCfgDraft((p) => ({
                            ...(p || {}),
                            model: v,
                            provider: opt?.provider || p?.provider || "",
                          }))
                        }
                      />
                      <Button size="small" loading={busyMode === "models"} onClick={handleLoadModels}>
                        加载可用模型
                      </Button>
                      <Select
                        size="small"
                        style={{ width: 160 }}
                        value={cfgDraft?.thinking || "medium"}
                        onChange={(v) => setCfgDraft((p) => ({ ...(p || {}), thinking: v }))}
                        options={THINKING_OPTIONS}
                      />
                      <Button size="small" type="primary" loading={busyMode === "config"} onClick={handleSaveConfig}>
                        保存配置
                      </Button>
                    </Space>
                    <Table
                      size="small"
                      rowKey="id"
                      pagination={false}
                      dataSource={providers}
                      columns={[
                        { title: "Provider", dataIndex: "id", width: 140, render: (v) => <Text code>{v}</Text> },
                        { title: "渠道说明", dataIndex: "label" },
                        {
                          title: "鉴权形态",
                          dataIndex: "auth_type",
                          width: 130,
                          render: (v) => <Tag>{v === "subscription" ? "账号订阅" : v === "subscription_or_api" ? "订阅 / API" : v === "local" ? "本机免密" : "API Key"}</Tag>,
                        },
                        {
                          title: "就绪状态",
                          dataIndex: "status",
                          width: 110,
                          render: (v, row) => (
                            <Badge
                              status={row.ready ? "success" : v === "unchecked" ? "default" : "warning"}
                              text={row.ready ? "已就绪" : v === "unchecked" ? "待探测" : "未登录"}
                            />
                          ),
                        },
                        {
                          title: "登录命令",
                          dataIndex: "login_cmd",
                          width: 260,
                          render: (cmd) => (
                            <Space size={6}>
                              <Text code style={{ fontSize: 11 }}>{cmd}</Text>
                              <Typography.Link style={{ fontSize: 11 }} onClick={() => handleCopyCmd(cmd)}>
                                复制
                              </Typography.Link>
                            </Space>
                          ),
                        },
                      ]}
                    />
                  </Space>
                ),
              },
            ]}
          />
        </Space>
      </ProCard>

      {/* 2. 8 维全量证据包 + 跨维度冲突矩阵 */}
      {activeDossier ? (
        <ProCard
          bordered
          title={
            <Space size={8} wrap>
              <span>证据包 · {activeDossier.ticker}</span>
              <Tag color="blue">{activeDossier.depth === "full" ? "完整" : "快速"}</Tag>
              {cov ? capTag(cov.confidence_cap) : null}
            </Space>
          }
          extra={
            <Space size={10} wrap>
              <Text type="secondary" style={{ ...MONO, fontSize: 11 }}>
                ID {activeDossier.dossier_id} · as_of {fmt.dash(activeDossier.as_of)} · 耗时 {fmt.num(activeDossier.elapsed_ms, 0)}ms
              </Text>
            </Space>
          }
        >
          {cov ? (
            <Row gutter={[16, 12]} align="middle" style={{ marginBottom: 14 }}>
              <Col xs={24} md={10}>
                <Space direction="vertical" size={2} style={{ width: "100%" }}>
                  <Text type="secondary" style={{ fontSize: 12 }}>
                    数据覆盖率（完整 {cov.ok} · 降级 {cov.degraded} · 缺失 {cov.missing} / 共 {cov.total} 维）
                  </Text>
                  <Progress
                    percent={Math.round((cov.score || 0) * 100)}
                    format={(pct) => `${pct}%`}
                    status={cov.score >= 0.75 ? "success" : cov.score >= 0.5 ? "normal" : "exception"}
                    size="small"
                  />
                </Space>
              </Col>
              <Col xs={24} md={14}>
                {conflicts.length === 0 ? (
                  <Alert type="success" showIcon message="无显著维度冲突" />
                ) : (
                  <Space direction="vertical" size={6} style={{ width: "100%" }}>
                    {conflicts.map((item) => (
                      <Alert
                        key={item.id}
                        type={severityColor(item.severity)}
                        showIcon
                        message={item.title}
                        description={<Text style={{ fontSize: 12 }}>{item.detail}</Text>}
                      />
                    ))}
                  </Space>
                )}
              </Col>
            </Row>
          ) : null}

          <Row gutter={[10, 10]}>
            {DIMENSION_META.map((meta) => {
              const d = dims[meta.key] || {};
              return (
                <Col key={meta.key} xs={24} sm={12} lg={6}>
                  <ProCard
                    size="small"
                    bordered
                    className="mwg-isolated-panel"
                    title={<span style={{ fontSize: 12.5 }}>{meta.title}</span>}
                    extra={statusTag(d.status)}
                    style={{ height: "100%" }}
                  >
                    <Paragraph style={{ fontSize: 12, marginBottom: 6 }} ellipsis={{ rows: 3, expandable: true }}>
                      {d.summary || (d.error && d.error.message) || "无可用摘要"}
                    </Paragraph>
                    <Text type="secondary" style={{ ...MONO, fontSize: 11, display: "block" }}>
                      来源：{fmt.dash(d.source)}
                    </Text>
                    <Text type="secondary" style={{ ...MONO, fontSize: 11, display: "block" }}>
                      as_of：{fmt.dash(d.as_of)} · {fmt.num(d.ms, 0)}ms
                    </Text>
                  </ProCard>
                </Col>
              );
            })}
          </Row>
        </ProCard>
      ) : null}

      {/* 3. 综合研判 */}
      {analysisResult ? (
        <ProCard
          bordered
          title="综合研判"
          extra={
            <Space size={8} wrap>
              {analysisResult.analysis && analysisResult.analysis.markdown ? (
                <>
                  <Select
                    size="small"
                    style={{ width: 105 }}
                    value={publishRating}
                    onChange={setPublishRating}
                    options={Object.entries(RATING_CN).map(([k, v]) => ({ value: k, label: `${v} (${k})` }))}
                  />
                  <Button
                    size="small"
                    type="primary"
                    loading={busyMode === "publish"}
                    onClick={handlePublishReport}
                  >
                    发布研报
                  </Button>
                </>
              ) : null}
              <Tag color={analysisResult.brain_ready ? "success" : "warning"}>
                {analysisResult.mode === "full_synthesis"
                  ? "完整研判"
                  : analysisResult.mode === "dossier_only"
                    ? "仅证据包"
                    : "推理异常"}
              </Tag>
            </Space>
          }
        >
          {publishedReport && publishedReport.ok ? (
            <Alert
              type="success"
              showIcon
              style={{ marginBottom: 10 }}
              message={`已落库为正式研报（ID：${publishedReport.report?.id}）`}
              description={
                <Space size={12} wrap>
                  <Typography.Link href={publishedReport.research_url || "#/research"}>前往研究报告页查看</Typography.Link>
                  <Typography.Link href={publishedReport.pdf_url} target="_blank">导出 PDF</Typography.Link>
                </Space>
              }
            />
          ) : null}
          {analysisResult.brain_notice ? (
            <Alert type="warning" showIcon message="当前尚未登录 AI 订阅 / API Key" description={analysisResult.brain_notice} />
          ) : null}
          {analysisResult.brain_error ? (
            <Alert
              type="error"
              showIcon
              message="分析失败"
              description={analysisResult.brain_error.message || analysisResult.brain_error.code}
            />
          ) : null}
          {analysisResult.structured_decision ? (
            <Descriptions size="small" bordered column={3} style={{ marginTop: 10, marginBottom: 12 }}>
              <Descriptions.Item label="评级">
                <Tag color="blue">
                  {RATING_CN[analysisResult.structured_decision.rating] || analysisResult.structured_decision.rating}
                </Tag>
              </Descriptions.Item>
              <Descriptions.Item label="参考入场价">
                <span style={MONO}>{fmt.dash(analysisResult.structured_decision.entry_price)}</span>
              </Descriptions.Item>
              <Descriptions.Item label="失效条件价（Pre-Mortem）">
                <span style={MONO}>{fmt.dash(analysisResult.structured_decision.invalidation_price)}</span>
              </Descriptions.Item>
              <Descriptions.Item label="失效条件" span={3}>
                {fmt.dash(analysisResult.structured_decision.invalidation_rule)}
              </Descriptions.Item>
              <Descriptions.Item label="核心依据" span={3}>
                {fmt.dash(analysisResult.structured_decision.thesis)}
              </Descriptions.Item>
            </Descriptions>
          ) : null}
          {analysisResult.auto_trade ? (
            <Alert
              type={analysisResult.auto_trade.counts?.executed > 0 ? "success" : "info"}
              showIcon
              style={{ marginBottom: 12 }}
              message="本地模拟盘自动交易联动结果"
              description={
                analysisResult.auto_trade.skipped
                  ? analysisResult.auto_trade.reason
                  : `成交 ${analysisResult.auto_trade.counts?.executed ?? 0} 笔 · 跳过 ${analysisResult.auto_trade.counts?.skipped ?? 0} 笔 · 幂等去重 ${analysisResult.auto_trade.counts?.duplicate_skipped ?? 0} 笔`
              }
            />
          ) : null}
          {analysisResult.analysis && analysisResult.analysis.markdown ? (
            <div style={{ marginTop: 8 }}>
              <Markdown text={analysisResult.analysis.markdown} />
            </div>
          ) : null}
        </ProCard>
      ) : null}

      {/* 4. 交互追问 + 事后校准 */}
      <Row gutter={[12, 12]} className="mwg-deferred-section">
        <Col xs={24} lg={10}>
          <ProCard
            bordered
            title="交互追问"
            extra={
              <Space size={8}>
                <Checkbox checked={attachDossier} onChange={(e) => setAttachDossier(e.target.checked)}>
                  附带证据包
                </Checkbox>
                <Button size="small" danger ghost onClick={handleAbortChat}>
                  中止
                </Button>
              </Space>
            }
          >
            <Space direction="vertical" size={8} style={{ width: "100%" }}>
              {chatHistory.length > 0 ? (
                <div
                  role="log"
                  aria-live="polite"
                  aria-relevant="additions text"
                  aria-busy={busyMode === "chat"}
                  className="mwg-scroll-pane"
                  style={{ maxHeight: 260, overflowY: "auto", paddingRight: 4 }}
                >
                  {chatHistory.map((item, idx) => (
                    <div key={item.id || idx} style={{ marginBottom: 8 }}>
                      <Space size={4} wrap style={{ marginBottom: 2 }}>
                        <Tag color={item.role === "user" ? "blue" : item.role === "error" ? "error" : "green"}>
                          {item.role === "user" ? "我" : item.role === "error" ? "错误" : item.streaming ? "分析助手（生成中…）" : "分析助手"}
                        </Tag>
                        {(item.tools || []).map((t, tidx) => (
                          <Tag key={t.id || tidx} color={t.isError ? "error" : t.done ? "cyan" : "processing"}>
                            {t.done ? "✓" : "…"} {t.name}
                          </Tag>
                        ))}
                      </Space>
                      <div>
                        <Text style={{ fontSize: 12.5, whiteSpace: "pre-wrap" }}>{item.text || (item.streaming ? "正在生成…" : "")}</Text>
                      </div>
                    </div>
                  ))}
                </div>
              ) : null}
              <form
                onSubmit={(event) => {
                  event.preventDefault();
                  handleChatSend();
                }}
              >
                <label htmlFor="pi-chat-input" className="visually-hidden">
                  输入研究问题
                </label>
                <Space.Compact style={{ width: "100%" }}>
                  <Input
                    id="pi-chat-input"
                    value={chatInput}
                    onChange={(e) => setChatInput(e.target.value)}
                    onKeyDown={handleChatKeyDown}
                    placeholder="输入研究问题，Enter 发送"
                  />
                  <Button type="primary" htmlType="submit" loading={busyMode === "chat"}>
                    发送
                  </Button>
                </Space.Compact>
              </form>
            </Space>
          </ProCard>
        </Col>

        <Col xs={24} lg={14}>
          <ProCard
            bordered
            title={`事后校准（${label}）`}
            loading={calibration.loading}
            extra={
              <Space size={8}>
                <Button size="small" loading={busyMode === "eval"} onClick={handleEvaluateCalibration}>
                  回填校准
                </Button>
                <Typography.Link onClick={() => calibration.refresh()}>刷新</Typography.Link>
              </Space>
            }
          >
            {calSummary ? (
              <Row gutter={[12, 8]} style={{ marginBottom: 10 }}>
                <Col span={6}>
                  <Statistic title="登记总数" value={calSummary.total} valueStyle={{ fontSize: 18, ...MONO }} />
                </Col>
                <Col span={6}>
                  <Statistic
                    title="T+5 胜率"
                    value={calSummary.t5_hit_rate !== null ? `${(calSummary.t5_hit_rate * 100).toFixed(1)}%` : "—"}
                    valueStyle={{ fontSize: 18, ...MONO }}
                  />
                </Col>
                <Col span={6}>
                  <Statistic
                    title="T+20 胜率"
                    value={calSummary.t20_hit_rate !== null ? `${(calSummary.t20_hit_rate * 100).toFixed(1)}%` : "—"}
                    valueStyle={{ fontSize: 18, ...MONO }}
                  />
                </Col>
                <Col span={6}>
                  <Statistic
                    title="失效命中"
                    value={calSummary.invalidated_count}
                    valueStyle={{ fontSize: 18, ...MONO }}
                  />
                </Col>
              </Row>
            ) : null}
            {calItems.length === 0 ? (
              <Empty
                image={Empty.PRESENTED_IMAGE_SIMPLE}
                description={<Text type="secondary">尚无校准记录</Text>}
              />
            ) : (
              <Table
                size="small"
                rowKey="id"
                pagination={{ pageSize: 5 }}
                dataSource={calItems}
                columns={[
                  { title: "标的", dataIndex: "ticker", width: 105, render: (v) => <Text strong style={MONO}>{v}</Text> },
                  { title: "评级", dataIndex: "rating", width: 75, render: (v) => <Tag>{RATING_CN[v] || v}</Tag> },
                  { title: "基准日", dataIndex: "as_of", width: 100, render: (v) => <span style={MONO}>{fmt.dash(v)}</span> },
                  { title: "T+5", dataIndex: "t5_return", width: 80, align: "right", render: (v) => <span style={MONO}>{v !== null && v !== undefined ? fmt.signed(v, 2, "%") : "待回填"}</span> },
                  { title: "T+20", dataIndex: "t20_return", width: 80, align: "right", render: (v) => <span style={MONO}>{v !== null && v !== undefined ? fmt.signed(v, 2, "%") : "待回填"}</span> },
                  { title: "失效", dataIndex: "invalidated", width: 70, render: (v) => (v ? <Tag color="error">触发</Tag> : <Tag color="default">未触发</Tag>) },
                ]}
              />
            )}
          </ProCard>
        </Col>
      </Row>
    </Space>
  );
}
