// Pi 渠道登录面板：查看状态、发起登录、完成授权、退出登录。
// 密钥与 token 只在本机输入框停留一次，提交后立刻清空，页面与接口都不回显。
import React from "react";
import { Alert, Button, Input, Space, Table, Tag, Typography } from "antd";
import { getV3, postV3 } from "../services/api.js";

const { Text, Link } = Typography;

const ACTIVE_PHASES = new Set(["starting", "running", "waiting_input", "waiting_browser"]);

function phaseTag(session) {
  if (!session) return <Tag>无进行中的登录</Tag>;
  if (session.phase === "success") return <Tag color="success">登录成功</Tag>;
  if (session.phase === "error") return <Tag color="error">登录失败</Tag>;
  if (session.phase === "cancelled") return <Tag>已取消</Tag>;
  if (session.phase === "waiting_browser") return <Tag color="processing">等待浏览器授权</Tag>;
  if (session.phase === "waiting_input") return <Tag color="warning">等待完成授权</Tag>;
  return <Tag color="processing">登录进行中</Tag>;
}

export default function PiAuthPanel({ compact = false, onChanged }) {
  const [payload, setPayload] = React.useState(null);
  const [error, setError] = React.useState("");
  const [busy, setBusy] = React.useState("");
  const [draft, setDraft] = React.useState("");
  const pollRef = React.useRef(null);

  const session = payload?.session || null;
  const providers = Array.isArray(payload?.providers) ? payload.providers : [];
  const active = Boolean(session && ACTIVE_PHASES.has(session.phase));

  const apply = React.useCallback((body) => {
    if (body && body.ok) {
      setPayload(body);
      setError("");
      return body;
    }
    setError(body?.error?.message || "读取 Pi 登录状态失败");
    return body;
  }, []);

  const refresh = React.useCallback(async (checkProviders = true) => {
    const body = await getV3("brain/pi/auth", { check_providers: checkProviders ? "true" : "false" }, { refresh: true });
    return apply(body);
  }, [apply]);

  React.useEffect(() => {
    refresh(true).catch((err) => setError(String(err.message || err)));
  }, [refresh]);

  React.useEffect(() => {
    if (!active) {
      if (pollRef.current) {
        window.clearInterval(pollRef.current);
        pollRef.current = null;
      }
      return undefined;
    }
    pollRef.current = window.setInterval(() => {
      refresh(false).then((body) => {
        const phase = body?.session?.phase;
        if (phase === "success") {
          refresh(true).then(() => onChanged && onChanged());
        }
      }).catch(() => {});
    }, 2000);
    return () => {
      if (pollRef.current) {
        window.clearInterval(pollRef.current);
        pollRef.current = null;
      }
    };
  }, [active, onChanged, refresh]);

  const run = async (key, fn) => {
    setBusy(key);
    try {
      const body = await fn();
      if (!body?.ok) {
        setError(body?.error?.message || "操作失败");
        return body;
      }
      if (body.status) apply(body.status);
      else if (body.session !== undefined || body.providers) {
        setPayload((prev) => ({
          ...(prev || {}),
          ok: true,
          session: body.session !== undefined ? body.session : prev?.session,
          providers: body.providers || prev?.providers || [],
          ready_providers: body.ready_providers || prev?.ready_providers || [],
        }));
      }
      if (body.session?.phase === "success" || key.startsWith("logout:")) {
        await refresh(true);
        onChanged && onChanged();
      }
      setError("");
      return body;
    } catch (err) {
      setError(String(err.message || err));
      return null;
    } finally {
      setBusy("");
    }
  };

  const startLogin = (provider, method) => run(`login:${provider}:${method}`, () =>
    postV3("brain/pi/auth/login", { provider, method }));

  const submitValue = async () => {
    const value = draft;
    setDraft("");
    await run("submit", () => postV3("brain/pi/auth/submit", { value }));
  };

  const columns = [
    { title: "渠道", dataIndex: "id", width: 140, render: (v) => <Text code>{v}</Text> },
    { title: "说明", dataIndex: "label", ellipsis: true },
    {
      title: "状态",
      dataIndex: "ready",
      width: 100,
      render: (ready, row) => (
        <Tag color={ready ? "success" : "warning"}>{ready ? "已登录" : (row.status === "unchecked" ? "待探测" : "未登录")}</Tag>
      ),
    },
    {
      title: "操作",
      width: compact ? 260 : 320,
      render: (_, row) => (
        <Space size={6} wrap>
          {row.auth_type !== "api_key" ? (
            <Button size="small" type="primary" loading={busy === `login:${row.id}:oauth`} onClick={() => startLogin(row.id, "oauth")}>
              登录
            </Button>
          ) : null}
          {row.auth_type !== "subscription" ? (
            <Button size="small" loading={busy === `login:${row.id}:api_key`} onClick={() => startLogin(row.id, "api_key")}>
              API Key
            </Button>
          ) : null}
          <Button size="small" danger loading={busy === `logout:${row.id}`} onClick={() => run(`logout:${row.id}`, () => postV3("brain/pi/auth/logout", { provider: row.id }))}>
            退出
          </Button>
        </Space>
      ),
    },
  ];

  return (
    <Space direction="vertical" size={10} style={{ width: "100%" }}>
      <Space size={8} wrap>
        {phaseTag(session)}
        <Text type="secondary" style={{ fontSize: 12 }}>
          已就绪 {(payload?.ready_providers || []).length} 个渠道 · 页面不显示密钥或 token
        </Text>
        <Button size="small" loading={busy === "refresh"} onClick={() => run("refresh", () => refresh(true))}>
          刷新状态
        </Button>
        {active ? (
          <Button size="small" danger loading={busy === "cancel"} onClick={() => run("cancel", () => postV3("brain/pi/auth/cancel", {}))}>
            取消登录
          </Button>
        ) : null}
      </Space>

      {error ? <Alert type="error" showIcon message={error} /> : null}
      {payload && payload.installed === false ? (
        <Alert type="warning" showIcon message="未找到 pi 命令，无法发起登录。" />
      ) : null}

      {session && session.phase !== "cancelled" && (session.auth_url || session.user_code || session.prompt || session.message) ? (
        <Alert
          type={session.phase === "error" ? "error" : session.phase === "success" ? "success" : "info"}
          showIcon
          message={session.message || "请完成授权"}
          description={(
            <Space direction="vertical" size={8} style={{ width: "100%" }}>
              {session.auth_url ? (
                <Space size={8} wrap>
                  <Link href={session.auth_url} target="_blank" rel="noreferrer">打开授权页</Link>
                  <Text copyable={{ text: session.auth_url }} style={{ fontSize: 12 }}>复制授权链接</Text>
                </Space>
              ) : null}
              {session.user_code ? (
                <Text>
                  设备码：<Text code copyable>{session.user_code}</Text>
                </Text>
              ) : null}
              {session.prompt ? <Text type="secondary">{session.prompt}</Text> : null}
              {session.phase === "waiting_input" || session.prompt ? (
                <Space.Compact style={{ width: "100%", maxWidth: 520 }}>
                  {session.prompt_secret ? (
                    <Input.Password
                      value={draft}
                      onChange={(event) => setDraft(event.target.value)}
                      placeholder="输入后提交，页面不会回显"
                      autoComplete="off"
                    />
                  ) : (
                    <Input
                      value={draft}
                      onChange={(event) => setDraft(event.target.value)}
                      placeholder="粘贴回调地址、授权码，或按提示留空后提交"
                      autoComplete="off"
                    />
                  )}
                  <Button type="primary" loading={busy === "submit"} onClick={submitValue}>提交</Button>
                </Space.Compact>
              ) : null}
            </Space>
          )}
        />
      ) : null}

      <Table
        size="small"
        rowKey="id"
        pagination={false}
        dataSource={providers}
        columns={columns}
        locale={{ emptyText: payload ? "暂无渠道状态" : "正在读取登录状态…" }}
      />
    </Space>
  );
}
