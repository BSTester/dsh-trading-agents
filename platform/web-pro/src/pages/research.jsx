// V3 工作台「研究报告」页（Ant Design Pro）——研报的**查看**入口。
//
// 能力边界（与仓库纪律一致，页面内也写明）：
//   * **生成**研报走单大脑全维分析（skills/quant-analysis + Pi 单大脑工作台 / Harness 对话）→
//     research_publish(run_id, ticker, rating, report, sources) 落工作台 store；
//     值勤队列（daily_brief / factor_patrol / mining_round）由 install/research-duty.timer
//     驱动 `dsh --profile headless` 消费。本页只读展示已发布研报、8 维证据包与值勤队列。
//   * 本页只读展示：研报（markdown 正文 + 来源）、研究 run、量化预览、活动流、值勤队列。
// 数据：GET /api/v3/research（工作台快照：runs/reports/previews/activity）
//      GET /api/v3/research/tasks（值勤队列，HTTP-only 读端点）
import React from "react";
import { Alert, Badge, Button, Col, DatePicker, Descriptions, Drawer, Empty, Input, Progress, Row, Select, Space, Table, Tag, Tooltip, Typography } from "antd";
import { ProCard } from "@ant-design/pro-components";
import { fmt, getV3, noSourceText, useV3 } from "../services/api.js";
import { STAT, statNotes, statState, statText } from "../lib/stat-core.js";
import { MarketNote, envelopeError, marketLabel, tickerMarket, useMarket } from "../services/marketContext.jsx";
import { Markdown } from "../lib/markdown.jsx";

const { Text } = Typography;

/** 标的是否属于当前市场：前缀可判定时严格过滤；无法判定归属的行保留（不臆测、不替它选市场）。 */
function inMarket(ticker, market) {
  const owner = tickerMarket(ticker);
  return owner === null || owner === market;
}

/** 值勤任务的市场：task.market 缺失时不臆测归属，保留展示。 */
function taskInMarket(task, market) {
  const owner = String(task?.market ?? "").trim().toUpperCase();
  if (!owner) return true;
  return owner === market;
}

/** 信封失败原因（HTTP 200 + ok:false）：`error.code：error.message` + 有 error.detail 时追加
 *  「真实原因」（统一口径见 services/marketContext.jsx 的 envelopeError）。 */
function envErr(env) {
  return envelopeError(env, "接口未返回 error.code/message");
}

/** run 状态展示：服务端只给 running/completed/cancelled；running 且超 2 小时按「已中断」派生展示
 *  （与工作台既有口径一致：只改读视图，不改写磁盘数据）。 */
function runStatus(run) {
  const started = Date.parse(run?.started_at ?? "");
  const ageMinutes = Number.isFinite(started) ? (Date.now() - started) / 60000 : null;
  const raw = String(run?.status ?? "unknown");
  if (raw === "running" && ageMinutes !== null && ageMinutes > 120) {
    return { text: "已中断（超 2 小时仍 running）", color: "orange", derived: true, raw };
  }
  const map = {
    completed: { text: "已完成", color: "green" },
    running: { text: "进行中", color: "processing" },
    cancelled: { text: "已取消", color: "default" },
    abandoned: { text: "已中断", color: "orange" },
  };
  return { ...(map[raw] ?? { text: raw, color: "default" }), raw };
}

function ratingTag(report) {
  const label = report?.rating_label ?? report?.rating ?? "—";
  const code = String(report?.rating ?? "").toLowerCase();
  const color = code.includes("buy") || code.includes("overweight") ? "green"
    : code.includes("sell") || code.includes("underweight") ? "red" : "default";
  return <Tag color={color}>{String(label)}</Tag>;
}

export default function ResearchPage() {
  const { market } = useMarket();
  // 研报 / 研究 run / 值勤队列都按当前市场取（显式带 market；该市场没有研报是空态，不是「无数据源」）
  const research = useV3("research", { market });
  const tasks = useV3("research/tasks", { market });
  const dossiers = useV3("dossiers", { market, limit: 20 }, [market]);
  const dossierRows = Array.isArray(dossiers.value?.items) ? dossiers.value.items : [];
  const [dossierDrawer, setDossierDrawer] = React.useState({ open: false, loading: false, data: null, error: null });
  const openDossierDetail = async (dossierId) => {
    if (!dossierId) return;
    setDossierDrawer({ open: true, loading: true, data: null, error: null });
    try {
      const res = await getV3("dossiers/detail", { id: dossierId }, { refresh: true });
      if (res && res.ok && res.dossier) {
        setDossierDrawer({ open: true, loading: false, data: res.dossier, error: null });
      } else {
        setDossierDrawer({ open: true, loading: false, data: null, error: res?.error?.message || "加载证据包详情失败" });
      }
    } catch (err) {
      setDossierDrawer({ open: true, loading: false, data: null, error: String(err.message || err) });
    }
  };
  const [selectedId, setSelectedId] = React.useState(null);
  // 筛选：标的 / 评级 / 时间范围 / 关键词（只作用于列表与导出目标，不改动后端数据）
  const [filters, setFilters] = React.useState({ ticker: null, rating: null, range: null, keyword: "" });
  const [exporting, setExporting] = React.useState(null);

  // 页内再按标的所属市场收敛一次：后端已按 market 过滤，这里保证「同屏只有一个市场」的口径；
  // 前缀无法判定归属的行保留原样，不臆测。
  const reports = (Array.isArray(research.value?.reports) ? research.value.reports : []).filter((item) => inMarket(item.ticker, market));
  const runs = (Array.isArray(research.value?.runs) ? research.value.runs : []).filter((run) => inMarket(run.ticker, market));
  const previews = (Array.isArray(research.value?.previews) ? research.value.previews : []).filter((row) => inMarket(row.value?.ticker ?? row.value?.symbol, market));
  const activity = (Array.isArray(research.value?.activity) ? research.value.activity : []).filter((row) => inMarket(row.ticker, market));
  const queue = (Array.isArray(tasks.value?.tasks) ? tasks.value.tasks : []).filter((task) => taskInMarket(task, market));
  const allTickers = [...new Set(reports.map((item) => item.ticker).filter(Boolean))];
  const allRatings = [...new Set(reports.map((item) => item.rating_label ?? item.rating).filter(Boolean))];
  const filtered = reports.filter((item) => {
    if (filters.ticker && item.ticker !== filters.ticker) return false;
    if (filters.rating && (item.rating_label ?? item.rating) !== filters.rating) return false;
    if (filters.keyword) {
      const haystack = `${item.ticker ?? ""} ${item.report ?? ""}`.toLowerCase();
      if (!haystack.includes(filters.keyword.toLowerCase())) return false;
    }
    if (filters.range && filters.range[0] && filters.range[1]) {
      const at = Date.parse(item.published_at ?? "");
      const from = filters.range[0].startOf("day").valueOf();
      const to = filters.range[1].endOf("day").valueOf();
      if (!Number.isFinite(at) || at < from || at > to) return false;
    }
    return true;
  });
  const selected = filtered.find((item) => item.id === selectedId) ?? filtered[0] ?? null;

  /** 导出 PDF：服务端渲染（A4 暗色专业研报主题 + 封面页独占一页），直接下载/预览。 */
  const exportPdf = () => {
    if (!selected) return;
    setExporting("pdf");
    const url = `/api/v3/research/report.pdf?id=${encodeURIComponent(selected.id)}`;
    window.open(url, "_blank", "noopener");
    setTimeout(() => setExporting(null), 1200);
  };

  /** 导出 Markdown：正文与来源原样导出（与页面/ PDF 同源数据）。 */
  const exportMarkdown = () => {
    if (!selected) return;
    setExporting("md");
    const lines = [
      `# ${selected.ticker} 研究报告`,
      "",
      `- 评级：${selected.rating_label ?? selected.rating ?? "—"}（${selected.rating ?? "—"}）`,
      `- 账户模式：${selected.mode ?? "—"}`,
      `- 发布时间：${fmt.stamp(selected.published_at)}`,
      `- 研究 run：${selected.id}`,
      `- 会话：${selected.session_id ?? "—"}`,
      "",
      String(selected.report ?? ""),
      "",
      "## 来源与数据时间",
      "",
      "| 来源 | 数据时间 | 引用 |",
      "| --- | --- | --- |",
      ...(selected.sources ?? []).map((item) => `| ${item.name ?? "—"} | ${item.as_of ?? "—"} | ${item.reference ?? "—"} |`),
      "",
      `> 导出时间 ${new Date().toISOString()} · 量化决策平台 V3（研究记录原样导出，未改写正文）`,
    ];
    const blob = new Blob([lines.join("\n")], { type: "text/markdown;charset=utf-8" });
    const link = document.createElement("a");
    link.href = URL.createObjectURL(blob);
    link.download = `research-${String(selected.ticker ?? "report").replace(".", "_")}.md`;
    link.click();
    URL.revokeObjectURL(link.href);
    setExporting(null);
  };
  const running = runs.filter((run) => runStatus(run).raw === "running").length;

  /* ── 顶部计数三态（数字诚实性）─────────────────────────────────────────────
   * 两个信封（research / research/tasks）都可能「加载中」「HTTP 失败」「HTTP 200 + ok:false」，
   * 此前无论哪种，五个计数都直接渲染 `数组.length`＝0，与「该市场确实 0 篇研报」不可区分。
   * 这里统一走 stat-core：非真实读数渲染 `—`，并在下方列出每一项的原因。
   */
  const envOf = (env) => ({
    loading: env.loading,
    error: env.error || (env.value && env.value.ok === false ? envErr(env.value) : undefined),
  });
  const researchEnv = envOf(research);
  const tasksEnv = envOf(tasks);
  const counters = [
    { title: "已发布研报", value: reports.length, env: researchEnv, hint: `research_publish 落库 · 当前市场 ${market}` },
    { title: "研究 run", value: runs.length, env: researchEnv, hint: running > 0 ? `其中进行中 ${running}` : "无进行中" },
    { title: "量化预览", value: previews.length, env: researchEnv, hint: "signal / backtest / report" },
    { title: "活动流", value: activity.length, env: researchEnv, hint: "工作台记录的事件" },
    { title: "值勤队列", value: queue.length, env: tasksEnv, hint: "docs：日报/因子巡检/周度挖掘" },
  ].map((item) => ({
    ...item,
    state: statState(item.env, item.value, { missingReason: "接口未返回该桶" }),
  }));
  const counterNotes = statNotes(counters.map((item) => [item.title, item.state]));
  const counterFailed = counters.some((item) => item.state.state === STAT.ERROR);

  return (
    <Space direction="vertical" size={12} style={{ width: "100%" }}>
      {research.error ? <Alert type="error" showIcon message="研报数据读取失败" description={String(research.error)} /> : null}
      {research.value && research.value.ok === false ? (
        <Alert type="warning" showIcon
          message={`研报数据：${marketLabel(market)} 取不到`}
          description={<Text type="secondary" style={{ fontSize: 12 }}>{envErr(research.value)}（原文来自 GET /api/v3/research?market={market}）</Text>} />
      ) : null}
      {research.value?.recording_error ? (
        <Alert type="warning" showIcon message="工作台记录写入异常" description={String(research.value.recording_error)} />
      ) : null}

      <Alert type="info" showIcon
        message={`研报由单大脑全维分析（Pi 大脑 / Harness）生成，本页只读查看 · 当前市场：${marketLabel(market)}`}
        description={
          <Text type="secondary" style={{ fontSize: 12 }}>
            「出一份研报 / 深度分析某标的」由 <Text code>quant-analysis</Text> 技能与「决策大脑」页的 Pi 单大脑工作台执行
            （并发采集 8 维全量证据包 + 跨维度冲突矩阵 + 单大脑综合研判与反向证伪，已移除 12 角色辩论），成文后经
            <Text code>research_publish</Text> 落库；本页只展示已发布结果与量化预览，不下单、不启用策略。
            研报 / 研究 run 按标的所属市场过滤（显式带 <Text code>market={market}</Text>），值勤队列按 <Text code>task.market</Text> 过滤；
            该市场没有研报是空态（不是「无数据源」），切换页头市场即可查看其它市场。
          </Text>
        } />

      <ProCard bordered>
        <Row gutter={[12, 12]}>
          {counters.map((item) => (
            <Col key={item.title} xs={12} md={4}>
              <Text type="secondary" style={{ fontSize: 12 }}>{item.title}</Text>
              <div style={{ fontSize: 20, fontVariantNumeric: "tabular-nums" }}>{statText(item.state)}</div>
              <Text type="secondary" style={{ fontSize: 11 }}>
                {item.state.state === STAT.VALUE ? item.hint : item.state.reason}
              </Text>
            </Col>
          ))}
        </Row>
        {counterNotes.length > 0 ? (
          <Alert
            style={{ marginTop: 10 }}
            type={counterFailed ? "error" : "warning"}
            showIcon
            message={`有 ${counterNotes.length} 项暂无读数（显示「—」，不是 0）`}
            description={<Text type="secondary" style={{ fontSize: 11.5 }}>{counterNotes.join("；")}</Text>}
          />
        ) : null}
        <Text type="secondary" style={{ fontSize: 11 }}>
          模式 {fmt.dash(research.value?.mode)} · 快照时间 {fmt.stamp(research.value?.generated_at)} · 来源 {fmt.dash(research.value?.source)}
          {research.value?.notice ? ` · notice：${research.value.notice}` : ""}
        </Text>
        <MarketNote
          source={`GET /api/v3/research?market=${market} + GET /api/v3/research/tasks?market=${market}`}
          asOf={research.value?.generated_at}
          extra="研报 / 研究 run 按标的所属市场过滤，值勤队列按 task.market 过滤"
          style={{ display: "block", marginTop: 4 }}
        />
      </ProCard>

      <Row gutter={[12, 12]}>
        <Col xs={24} lg={9}>
          <ProCard title="研报列表" bordered
            extra={<Text type="secondary" style={{ fontSize: 11 }}>{`按发布时间倒序 · 命中 ${filtered.length}/${reports.length}`}</Text>}>
            <Space direction="vertical" size={8} style={{ width: "100%", marginBottom: 10 }}>
              <Space size={8} wrap>
                <Select size="small" allowClear placeholder="标的" style={{ width: 120 }}
                  value={filters.ticker} onChange={(value) => setFilters((prev) => ({ ...prev, ticker: value ?? null }))}
                  options={allTickers.map((ticker) => ({ value: ticker, label: ticker }))} />
                <Select size="small" allowClear placeholder="评级" style={{ width: 110 }}
                  value={filters.rating} onChange={(value) => setFilters((prev) => ({ ...prev, rating: value ?? null }))}
                  options={allRatings.map((rating) => ({ value: rating, label: rating }))} />
                <DatePicker.RangePicker size="small" style={{ width: 220 }}
                  value={filters.range} onChange={(range) => setFilters((prev) => ({ ...prev, range }))} />
              </Space>
              <Input size="small" allowClear placeholder="关键词（标的或正文）"
                value={filters.keyword} onChange={(event) => setFilters((prev) => ({ ...prev, keyword: event.target.value }))} />
              <Space size={8} wrap>
                <Button size="small" type="primary" ghost disabled={!selected} loading={exporting === "pdf"} onClick={exportPdf}
                  title="服务端渲染 A4 PDF：暗色专业研报主题 + 封面页独占一页（正文文字可选中）">
                  导出 PDF
                </Button>
                <Button size="small" disabled={!selected} loading={exporting === "md"} onClick={exportMarkdown}>
                  导出 Markdown
                </Button>
                <Text type="secondary" style={{ fontSize: 11 }}>导出对象 = 当前选中研报</Text>
              </Space>
            </Space>
            <Table
              size="small" rowKey={(row) => row.id} loading={research.loading}
              dataSource={filtered} pagination={false}
              locale={{ emptyText: <Empty imageStyle={{ display: "none" }} description={`${marketLabel(market)} 暂无已发布研报（研报按标的所属市场过滤，不是「无数据源」；可在「决策大脑」页或对话里运行 quant-analysis 生成，或切换市场查看其它市场）`} /> }}
              onRow={(row) => ({ onClick: () => setSelectedId(row.id), style: { cursor: "pointer" } })}
              columns={[
                { title: "标的", dataIndex: "ticker", width: 110 },
                { title: "评级", width: 90, render: (_, row) => ratingTag(row) },
                { title: "发布时间", dataIndex: "published_at", width: 150, render: (v) => fmt.stamp(v) },
                { title: "来源数", width: 80, render: (_, row) => (row.sources ?? []).length },
              ]} />
            <MarketNote
              source={`GET /api/v3/research?market=${market} · reports`}
              extra={`${marketLabel(market)} 研报 ${reports.length} 篇（按标的所属市场过滤）`}
              style={{ display: "block", marginTop: 8 }}
            />
          </ProCard>
        </Col>
        <Col xs={24} lg={15}>
          <ProCard title={selected ? `研报正文 · ${selected.ticker}` : "研报正文"} bordered
            extra={selected ? <Button size="small" onClick={() => setSelectedId(selected.id)}>当前选中</Button> : null}>
            {selected ? (
              <Space direction="vertical" size={10} style={{ width: "100%" }}>
                <Descriptions size="small" column={2} bordered
                  items={[
                    { key: "id", label: "run id", children: <Text code>{selected.id}</Text> },
                    { key: "rating", label: "评级", children: ratingTag(selected) },
                    { key: "mode", label: "模式", children: fmt.dash(selected.mode) },
                    { key: "session", label: "会话", children: fmt.dash(selected.session_id) },
                    { key: "published", label: "发布时间", children: fmt.stamp(selected.published_at) },
                    { key: "sources", label: "来源数", children: (selected.sources ?? []).length },
                  ]} />
                <div className="report-doc"
                  style={{ border: "1px solid #232b37", borderRadius: 8, padding: "14px 18px" }}>
                  <Markdown text={String(selected.report ?? "")} />
                </div>
                <Text type="secondary" style={{ fontSize: 11 }}>
                  正文渲染主题与导出 PDF 同源（.report-doc ↔ server/v3_report.py 的 REPORT_CSS，同一组设计 token）
                </Text>
                <Table size="small" rowKey={(row) => `${row.name}-${row.reference}`} pagination={false}
                  dataSource={selected.sources ?? []} locale={{ emptyText: "该研报未附来源（发布时要求至少一项）" }}
                  columns={[
                    { title: "来源", dataIndex: "name", width: 160 },
                    { title: "数据时间", dataIndex: "as_of", width: 130 },
                    { title: "引用", dataIndex: "reference", ellipsis: true },
                  ]} />
              </Space>
            ) : (
              <Space direction="vertical" size={6} style={{ width: "100%" }}>
                <Empty imageStyle={{ display: "none" }} description={`${marketLabel(market)} 暂无选中研报：该市场没有已发布研报（按标的所属市场过滤，不是「无数据源」）`} />
                <MarketNote source={`GET /api/v3/research?market=${market} · reports`} />
              </Space>
            )}
          </ProCard>
        </Col>
      </Row>

      <ProCard title="研究 run（记录进度与中断）" bordered className="mwg-deferred-section">
        <Table size="small" rowKey={(row) => row.id} loading={research.loading} dataSource={runs} pagination={false}
          locale={{ emptyText: `${marketLabel(market)} 暂无研究 run 记录（按标的所属市场过滤）` }}
          columns={[
            { title: "run id", dataIndex: "id", width: 300, render: (v) => <Text code>{v}</Text> },
            { title: "标的", dataIndex: "ticker", width: 110 },
            { title: "状态", width: 200, render: (_, row) => {
              const status = runStatus(row);
              return <Tooltip title={status.derived ? "读视图派生：超 2 小时仍 running（不改写磁盘数据）" : null}>
                <Badge status={status.color} text={status.text} />
              </Tooltip>;
            } },
            { title: "开始", dataIndex: "started_at", width: 160, render: (v) => fmt.stamp(v) },
            { title: "结束", dataIndex: "settled_at", width: 160, render: (v) => fmt.stamp(v) },
            { title: "会话", dataIndex: "session_id", ellipsis: true },
          ]} />
        <Text type="secondary" style={{ fontSize: 11 }}>
          被中断的会话会永久停在 running：在对话里用 research_cancel（list / cancel / cancel_stale）处理；本页只展示。
        </Text>
        <MarketNote
          source={`GET /api/v3/research?market=${market} · runs`}
          extra={`${marketLabel(market)} 研究 run ${runs.length} 条（按标的所属市场过滤）`}
          style={{ display: "block", marginTop: 4 }}
        />
      </ProCard>

      <Row gutter={[12, 12]} className="mwg-deferred-section">
        <Col xs={24} lg={12}>
          <ProCard title="量化预览（不下单）" bordered>
            <Table size="small" rowKey={(row) => row.id} loading={research.loading} dataSource={previews} pagination={false}
              locale={{ emptyText: `${marketLabel(market)} 暂无量化预览（按标的所属市场过滤）` }}
              columns={[
                { title: "时间", dataIndex: "at", width: 150, render: (v) => fmt.stamp(v) },
                { title: "类型", dataIndex: "kind", width: 90, render: (v) => <Tag>{fmt.dash(v)}</Tag> },
                { title: "标的", width: 110, render: (_, row) => fmt.dash(row.value?.ticker ?? row.value?.symbol) },
                { title: "策略", width: 130, render: (_, row) => fmt.dash(row.value?.strategy_label ?? row.value?.strategy) },
                { title: "来源", dataIndex: "execution_source", ellipsis: true, render: (v) => fmt.dash(v) },
              ]} />
            <Text type="secondary" style={{ fontSize: 11 }}>
              预览来自 quant_signal / quant_backtest / quant_report 等只读调用，仅作研究记录，不代表已下单或已启用策略。
            </Text>
            <MarketNote source={`GET /api/v3/research?market=${market} · previews`} extra={`${previews.length} 条（当前市场）`} style={{ display: "block", marginTop: 4 }} />
          </ProCard>
        </Col>
        <Col xs={24} lg={12}>
          <ProCard title="活动流" bordered>
            <Table size="small" rowKey={(row) => row.id} loading={research.loading} dataSource={activity.slice(0, 15)} pagination={false}
              locale={{ emptyText: `${marketLabel(market)} 暂无活动记录（按标的所属市场过滤）` }}
              columns={[
                { title: "时间", dataIndex: "at", width: 150, render: (v) => fmt.stamp(v) },
                { title: "事件", dataIndex: "kind", width: 150 },
                { title: "标的", dataIndex: "ticker", width: 110, render: (v) => fmt.dash(v) },
              ]} />
            <MarketNote source={`GET /api/v3/research?market=${market} · activity`} extra={`显示 ${Math.min(15, activity.length)}/${activity.length} 条（当前市场）`} style={{ display: "block", marginTop: 4 }} />
          </ProCard>
        </Col>
      </Row>

      <ProCard title="已落盘 8 维全量证据包（/api/v3/dossiers）" bordered className="mwg-deferred-section"
        extra={<Typography.Link onClick={() => dossiers.refresh()}>刷新</Typography.Link>}>
        <Table size="small" rowKey={(row) => row.dossier_id} loading={dossiers.loading} dataSource={dossierRows} pagination={{ pageSize: 6 }}
          locale={{ emptyText: `${marketLabel(market)} 尚无已落盘证据包（可在「决策大脑」页一键采集）` }}
          onRow={(row) => ({ onClick: () => openDossierDetail(row.dossier_id), style: { cursor: "pointer" } })}
          columns={[
            { title: "证据包 ID", dataIndex: "dossier_id", width: 210, render: (v) => <Text code>{v}</Text> },
            { title: "标的", dataIndex: "ticker", width: 110, render: (v) => <Text strong>{v}</Text> },
            { title: "深度", dataIndex: "depth", width: 80, render: (v) => <Tag color={v === "full" ? "blue" : "default"}>{v}</Tag> },
            { title: "覆盖率", width: 95, render: (_, row) => `${Math.round((row.coverage?.score || 0) * 100)}%` },
            { title: "冲突预警", dataIndex: "conflict_count", width: 95, render: (v) => <Tag color={v > 0 ? "warning" : "success"}>{v ?? 0} 条</Tag> },
            { title: "as_of", dataIndex: "as_of", width: 110 },
            { title: "采集时间", dataIndex: "created_at", width: 165, render: (v) => fmt.stamp(v) },
            {
              title: "操作",
              width: 90,
              render: (_, row) => (
                <Button
                  size="small"
                  type="link"
                  aria-label={`查看详情 ${row.ticker} ${row.dossier_id}`}
                  onClick={(e) => { e.stopPropagation(); openDossierDetail(row.dossier_id); }}
                >
                  查看详情
                </Button>
              ),
            },
          ]} />
        <MarketNote source={`GET /api/v3/dossiers?market=${market}`} extra={`${dossierRows.length} 条`} style={{ display: "block", marginTop: 4 }} />
      </ProCard>

      <Drawer
        width={820}
        open={dossierDrawer.open}
        onClose={() => setDossierDrawer({ open: false, loading: false, data: null, error: null })}
        title={dossierDrawer.data ? `8 维全量证据包 · ${dossierDrawer.data.ticker} (${dossierDrawer.data.dossier_id})` : "8 维全量证据包详情"}
      >
        {dossierDrawer.loading ? (
          <Text type="secondary">正在加载完整 8 维证据包…</Text>
        ) : dossierDrawer.error ? (
          <Alert type="error" showIcon message={dossierDrawer.error} />
        ) : dossierDrawer.data ? (
          <Space direction="vertical" size={12} style={{ width: "100%" }}>
            <Descriptions size="small" bordered column={3}>
              <Descriptions.Item label="标的"><Text strong>{dossierDrawer.data.ticker}</Text></Descriptions.Item>
              <Descriptions.Item label="市场">{fmt.dash(dossierDrawer.data.market)}</Descriptions.Item>
              <Descriptions.Item label="深度">{fmt.dash(dossierDrawer.data.depth)}</Descriptions.Item>
              <Descriptions.Item label="as_of">{fmt.dash(dossierDrawer.data.as_of)}</Descriptions.Item>
              <Descriptions.Item label="置信上限">
                <Tag color={dossierDrawer.data.coverage?.confidence_cap === "high" ? "success" : dossierDrawer.data.coverage?.confidence_cap === "medium" ? "warning" : "error"}>
                  {fmt.dash(dossierDrawer.data.coverage?.confidence_cap)}
                </Tag>
              </Descriptions.Item>
              <Descriptions.Item label="采集耗时">{fmt.num(dossierDrawer.data.elapsed_ms, 0)} ms</Descriptions.Item>
            </Descriptions>
            <div>
              <Text type="secondary" style={{ fontSize: 12 }}>
                数据完整度（完整 {dossierDrawer.data.coverage?.ok ?? 0} · 降级 {dossierDrawer.data.coverage?.degraded ?? 0} · 缺失 {dossierDrawer.data.coverage?.missing ?? 0} / 共 {dossierDrawer.data.coverage?.total ?? 8} 维）
              </Text>
              <Progress percent={Math.round((dossierDrawer.data.coverage?.score || 0) * 100)} size="small" />
            </div>
            {(dossierDrawer.data.conflict_matrix || []).length > 0 ? (
              <Space direction="vertical" size={6} style={{ width: "100%" }}>
                {dossierDrawer.data.conflict_matrix.map((c) => (
                  <Alert
                    key={c.id}
                    type={c.severity === "high" ? "error" : c.severity === "warn" ? "warning" : "info"}
                    showIcon
                    message={c.title}
                    description={<Text style={{ fontSize: 12 }}>{c.detail}</Text>}
                  />
                ))}
              </Space>
            ) : (
              <Alert type="success" showIcon message="跨维度冲突矩阵：未检测到显著冲突" />
            )}
            <Row gutter={[10, 10]}>
              {Object.entries(dossierDrawer.data.dimensions || {}).map(([key, dim]) => (
                <Col key={key} xs={24} md={12}>
                  <ProCard
                    size="small"
                    bordered
                    title={<Text code>{key}</Text>}
                    extra={<Tag color={dim?.status === "ok" ? "success" : dim?.status === "degraded" ? "warning" : "error"}>{dim?.status || "missing"}</Tag>}
                  >
                    <div style={{ fontSize: 12, marginBottom: 6 }}>{dim?.summary || dim?.error?.message || "无摘要"}</div>
                    <Text type="secondary" style={{ fontSize: 11, display: "block" }}>来源：{fmt.dash(dim?.source)}</Text>
                    <Text type="secondary" style={{ fontSize: 11, display: "block" }}>as_of：{fmt.dash(dim?.as_of)} · {fmt.num(dim?.ms, 0)} ms</Text>
                  </ProCard>
                </Col>
              ))}
            </Row>
          </Space>
        ) : null}
      </Drawer>

      <ProCard title="值勤研究队列（daily_brief / factor_patrol / mining_round）" bordered className="mwg-deferred-section"
        extra={<Text type="secondary" style={{ fontSize: 11 }}>消费入口：install/research-duty.timer → dsh --profile headless</Text>}>
        {tasks.error || (tasks.value && tasks.value.ok === false) ? (
          <Space direction="vertical" size={6} style={{ width: "100%" }}>
            <Alert type="warning" showIcon
              message={noSourceText("值勤队列", tasks.error ? String(tasks.error) : envErr(tasks.value))} />
            <MarketNote source={`GET /api/v3/research/tasks?market=${market}`} />
          </Space>
        ) : (
          <Table size="small" rowKey={(row) => row.task_id} loading={tasks.loading} dataSource={queue} pagination={false}
            locale={{ emptyText: `${marketLabel(market)} 队列为空（按 task.market 过滤）` }}
            columns={[
              { title: "任务", dataIndex: "task_id", width: 260, render: (v) => <Text code>{v}</Text> },
              { title: "类型", dataIndex: "kind", width: 130, render: (v) => <Tag color="blue">{fmt.dash(v)}</Tag> },
              { title: "as_of", dataIndex: "as_of", width: 110 },
              { title: "市场", dataIndex: "market", width: 90 },
              { title: "状态", dataIndex: "status", width: 110, render: (v) => fmt.dash(v) },
              { title: "标的数", width: 90, render: (_, row) => (row.payload?.symbols ?? []).length },
            ]} />
        )}
        <Text type="secondary" style={{ fontSize: 11 }}>
          队列由基础链作业按交易日入队；领取与回报（claim / report）只进 Harness 工具面——本页只读清单，不领取、不回报。
        </Text>
        <MarketNote
          source={`GET /api/v3/research/tasks?market=${market}`}
          extra={`${queue.length} 条（按 task.market = ${market} 过滤）`}
          style={{ display: "block", marginTop: 4 }}
        />
      </ProCard>
    </Space>
  );
}
