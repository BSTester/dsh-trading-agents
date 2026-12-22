# dsh-trading-agents

面向 A 股 / 港股 / 美股的 **单大脑全维量化投研与交易平台**（由 [`pi.dev`](https://pi.dev/) 驱动，支持独立 Web 应用与独立桌面应用双形态打包）：
彻底移除传统 12 角色多空/风控辩论，由确定性后端并发采集 **8 维全量真实证据包**（行情量价、资金面、基本面、量化因子与 ML、宏观事件、新闻情绪与 33 类事件、账户持仓风控、历史校准）与 **跨维度冲突矩阵**，交由单一 AI 大脑（原生接入 ChatGPT 订阅 / Google AI Ultra / Claude / Gemini / Copilot / DeepSeek / Grok / 本地 Ollama 等）输出带出处、带冲突裁决与反向证伪的结构化研判，并通过 T+5 / T+20 真实日 K 线自动回填事后校准。

装上后你会得到：**Pi 单大脑全维综合分析**（`quant-analysis` + `/api/v3/dossier` + `/api/v3/brain/pi/analyze`）、
**快路径量化**（信号 / 回测 / 短线判断）、**研究院规则提案**（过机械验证门后必须由人在 Web 批准才上岗）、
**值班研究员**、以及 **独立 Web 工作台（`http://127.0.0.1:8397`）与独立桌面应用（`desktop/` Electron）**。

**边界**：研究侧永不下单、永不启用策略；下单 / 改单 / 撤单 / 切模式只经工作台受约束入口（时段闸门 → 风控红线 → 人工确认）；
数据诚实——取不到就说取不到，标注来源与 `as_of`，不用估算值替代。

## 安装

**方式 A · 只装对话模式**

```bash
git clone https://github.com/BSTester/dsh-trading-agents "$HOME/.dsh/.agent-presets/dsh-trading-agents"
```

```powershell
git clone https://github.com/BSTester/dsh-trading-agents "$env:USERPROFILE\.dsh\.agent-presets\dsh-trading-agents"
```

**方式 C · 让 AI 帮你装**（把下面整段直接贴给 Harness 对话模式）：

> 请把 https://github.com/BSTester/dsh-trading-agents **完整安装**到本机（**不要只装 skill 基础模式**——
> 那只会有 skill 与 MCP 工具面，工作台与量化引擎都跑不起来）：
> ① 克隆到 `$HOME/.dsh/.agent-presets/dsh-trading-agents`；
> ② 在该目录执行 `./install.sh`（Windows 为 `.\install.ps1`）。它会准备统一 Python 依赖
> （含 `yfinance`、`akshare` 等数据层依赖与量化核心）、走富途授权向导、装五个 Harness 插件——
> `workbench`、`fin-data`、`trading-engine`、`futu-keepalive`、`platform-autostart`——并构建工作台前端；
> ③ 自检：`python scripts/install_plugins.py check --repo "$HOME/.dsh/.agent-presets/dsh-trading-agents" --dsh-home "$HOME/.dsh"`，
> 通过标准是打出「✅ 安装完整」；
> ④ 装完**重启 dsh web**（Host 插件需重启才加载）；
> ⑤ 启动工作台：`cd platform && ~/.dsh/trading-venv/bin/python -m server.run`，确认 `http://127.0.0.1:8397/healthz` 返回 200。

## 一键启动

```bash
# 1) 独立 Web 工作台（默认 http://127.0.0.1:8397）
cd "$HOME/.dsh/.agent-presets/dsh-trading-agents/platform" && ~/.dsh/trading-venv/bin/python -m server.run

# 2) 登录 Pi 单大脑（支持主流 AI 订阅或 API Key，任选其一）
npm install -g @earendil-works/pi-coding-agent
pi auth login openai          # ChatGPT 订阅 / OpenAI
pi auth login google-ai-ultra # Google AI Ultra 订阅
pi auth login anthropic       # Claude

# 3) 独立桌面应用（Electron，自动拉起本地工作台）
cd "$HOME/.dsh/.agent-presets/dsh-trading-agents/desktop" && npm install && npm start
```

## 免责声明

本项目仅供研究与技术演示，不构成投资建议。实盘交易风险由使用者自行承担。
