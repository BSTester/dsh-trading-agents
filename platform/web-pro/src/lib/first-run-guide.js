/** 首次使用分步引导：步骤定义与本机进度读写。不发起任何交易或策略写操作。 */

export const GUIDE_STORAGE_KEY = "workbench_first_run_guide_v1";

export const GUIDE_STEPS = [
  {
    id: "open",
    title: "打开软件，先认一下界面",
    page: "overview",
    pageName: "系统概览",
    anchor: "first-run-overview",
    goal: "确认工作台已经打开，并知道左边菜单和顶部状态栏分别看什么。",
    lookFor: [
      "左边是功能菜单：监控、研究、交易、系统。",
      "顶部能切换 A股 / 港股 / 美股。",
      "顶部徽章会显示「本地模拟盘」、自动交易开或关，以及当前总资产。",
      "如果是 Windows 桌面版，第一次也可能先进入「决策大脑」，这是正常的。",
    ],
    note: "这一步只看界面，不用点下单、扫描或开关。",
  },
  {
    id: "account",
    title: "看账户和资金",
    page: "overview",
    pageName: "系统概览",
    anchor: "first-run-overview",
    goal: "确认这是本地模拟盘：初始 10 万人民币，港股、美股、A 股共用这一笔钱。",
    lookFor: [
      "「总资产」和「本地 10 万 CNY 跨市场共享资金池」。",
      "可用共享现金、跨市场总市值。",
      "A 股、港股、美股各自有几只持仓。第一次打开通常都是 0。",
      "「全机会自动交易」当前是开启还是关闭。系统默认是开启。",
    ],
    note: "数字旁边如果写「无基准」「无数据源」，表示这项暂时算不出来，页面不会拿估计值凑数。",
  },
  {
    id: "market",
    title: "看三个市场的行情",
    page: "market",
    pageName: "行情与信号",
    anchor: "first-run-market",
    goal: "学会切换市场，并看懂 K 线、最新价和盘口；取不到的数据会如实写原因。",
    lookFor: [
      "用顶部或本页的 A股 / 港股 / 美股切换市场。",
      "K 线图和最近收盘价。能取到时会标明来源和日期；取不到会写原因，不会编价格。",
      "盘口区域。没配富途只读行情时，这里会提示凭据未配置或通道不可用，不会编造买卖档。",
      "自选行情。还没有自选池、也没有持仓时，会提示该市场没有自选池。",
    ],
    note: "看行情不需要先登录交易账户。实时盘口通常要另外配置富途只读行情。",
  },
  {
    id: "paper",
    title: "看模拟盘和自动交易结果",
    page: "execution",
    pageName: "执行与审批",
    anchor: "first-run-paper",
    goal: "找到模拟账户、持仓、委托，以及自动交易有没有真正做过事情。",
    lookFor: [
      "页头写着「本地模拟交易与自动执行」，并显示 10 万共享资金池。",
      "总资产、可用现金、持仓市值。",
      "下方标签：跨市场持仓、自动交易审计、委托记录、成交明细、资金流水。",
      "第一次打开这些表经常是空的，表示还没有成交，不是软件坏了。",
    ],
    note: "请先不要点「扫描三市场机会并自动交易」「重置资金」或手工下单。自动交易默认开启，后台也可能稍后自己扫描。",
  },
  {
    id: "pi",
    title: "登录 Pi，才能让 AI 说话",
    page: "settings",
    pageName: "接入与授权",
    anchor: "first-run-pi",
    goal: "找到 Pi 登录入口，看清当前有没有已登录的 AI 渠道。",
    lookFor: [
      "本页需要向下看，找到「Pi 登录授权」卡片。引导会尽量把这块滚到眼前。",
      "各渠道是「已登录」还是「未登录」。",
      "Windows 安装包已内嵌 Pi。如果仍提示「未找到 pi 命令」，页面本身登不上，需要先确认本机 Pi 可用。",
      "登录成功后，密钥和 token 不会显示在页面上。",
    ],
    note: "登录要用你自己的账号或 API Key。这一步只找到入口、看状态；没有账号可以先跳过，稍后再登。",
  },
  {
    id: "chat",
    title: "去 Agent 对话提问",
    page: "chat",
    pageName: "Agent 对话",
    anchor: "first-run-chat",
    goal: "知道在哪里提问，以及没登录时页面会怎样提示。",
    lookFor: [
      "顶部会显示当前市场、标的，以及渠道是否就绪。",
      "没登录时会出现黄条：「当前没有已登录的 AI 渠道」，并给出「接入与授权」链接。",
      "登录成功后，可在底部输入问题，按 Enter 发送。",
      "对话可以读取工作台数据，也可以做本地模拟盘操作；它不能做富途实盘。",
    ],
    note: "还没登录时，先回到上一步完成 Pi 登录。现在不必发送任何会下单的话。",
  },
];

export function emptyGuideState() {
  return { status: "pending", step: 0 };
}

export function clampStep(step) {
  const n = Number(step);
  if (!Number.isFinite(n)) return 0;
  return Math.max(0, Math.min(GUIDE_STEPS.length - 1, Math.trunc(n)));
}

export function readGuideState(storage) {
  try {
    const raw = storage?.getItem?.(GUIDE_STORAGE_KEY);
    if (!raw) return emptyGuideState();
    const parsed = JSON.parse(raw);
    const status = parsed?.status === "skipped" || parsed?.status === "done" ? parsed.status : "pending";
    return { status, step: clampStep(parsed?.step) };
  } catch {
    return emptyGuideState();
  }
}

export function writeGuideState(storage, state) {
  const next = {
    status: state?.status === "skipped" || state?.status === "done" ? state.status : "pending",
    step: clampStep(state?.step),
  };
  try {
    storage?.setItem?.(GUIDE_STORAGE_KEY, JSON.stringify(next));
  } catch {
    /* 隐私模式写不进去时，只保留本次打开期间的内存状态 */
  }
  return next;
}

export function shouldAutoOpen(state) {
  return !state || state.status === "pending";
}

export function scrollGuideAnchor(anchor, { tries = 40, intervalMs = 150 } = {}) {
  if (!anchor || typeof document === "undefined") return () => {};
  let cancelled = false;
  let timer = null;
  const reduce = typeof window !== "undefined"
    && typeof window.matchMedia === "function"
    && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  const attempt = (left) => {
    if (cancelled) return;
    const el = document.getElementById(anchor);
    if (el) {
      el.scrollIntoView({ behavior: reduce ? "auto" : "smooth", block: "start" });
      return;
    }
    if (left <= 0) return;
    timer = setTimeout(() => attempt(left - 1), intervalMs);
  };
  attempt(tries);
  return () => {
    cancelled = true;
    if (timer) clearTimeout(timer);
  };
}
