"use strict";

const { app, BrowserWindow, ipcMain, shell } = require("electron");
const { spawn, spawnSync } = require("node:child_process");
const fs = require("node:fs");
const http = require("node:http");
const os = require("node:os");
const path = require("node:path");

const HOST = process.env.QUANT_WORKBENCH_HOST || "127.0.0.1";
const PORT = Number(process.env.QUANT_WORKBENCH_PORT || 8397);
const BASE_URL = `http://${HOST}:${PORT}`;
const START_URL = `${BASE_URL}/#/brain`;

let mainWindow = null;
let backendProc = null;
let spawnedByUs = false;
let lastStderr = [];

function probeHealthz(timeoutMs = 1500) {
  return new Promise((resolve) => {
    const req = http.get(`${BASE_URL}/healthz`, { timeout: timeoutMs }, (res) => {
      res.resume();
      resolve(res.statusCode === 200);
    });
    req.on("error", () => resolve(false));
    req.on("timeout", () => {
      req.destroy();
      resolve(false);
    });
  });
}

function resolveRepoRoot() {
  if (app.isPackaged) {
    return process.resourcesPath;
  }
  return path.resolve(__dirname, "..");
}

function resolvePlatformDir() {
  if (app.isPackaged) {
    const packaged = path.join(process.resourcesPath, "platform");
    if (fs.existsSync(packaged)) return packaged;
  }
  return path.join(resolveRepoRoot(), "platform");
}

function pluginPythonPaths() {
  const root = resolveRepoRoot();
  return [
    path.join(root, "plugins", "datasource", "python"),
    path.join(root, "plugins", "core", "python"),
    path.join(root, "plugins", "workbench", "python"),
  ].filter((dir) => fs.existsSync(dir));
}

function resolveRuntimeDir() {
  if (app.isPackaged) {
    const packaged = path.join(process.resourcesPath, "runtime");
    if (fs.existsSync(packaged)) return packaged;
  }
  const localName = process.platform === "win32" ? "win-runtime" : "mac-runtime";
  const local = path.join(__dirname, localName);
  return fs.existsSync(local) ? local : null;
}

function resolveDshHome() {
  return process.env.DSH_HOME || path.join(os.homedir(), ".dsh");
}

function prepareLocalDataDirs() {
  const home = resolveDshHome();
  fs.mkdirSync(home, { recursive: true });
  fs.mkdirSync(path.join(home, "pi-sessions"), { recursive: true });
  const piAgent = process.env.PI_CODING_AGENT_DIR || path.join(os.homedir(), ".pi", "agent");
  fs.mkdirSync(piAgent, { recursive: true });
  return home;
}

function resolveBundledPython() {
  const runtime = resolveRuntimeDir();
  if (!runtime) return null;
  const candidates = [
    path.join(runtime, "python", "python.exe"),
    path.join(runtime, "python", "bin", "python3"),
    path.join(runtime, "python", "bin", "python"),
  ];
  return candidates.find((file) => fs.existsSync(file)) || null;
}

function resolveBundledPi() {
  const runtime = resolveRuntimeDir();
  if (!runtime) return null;
  const candidates = [
    path.join(runtime, "pi", "pi.exe"),
    path.join(runtime, "pi", "pi.cmd"),
    path.join(runtime, "pi", "pi"),
  ];
  return candidates.find((file) => fs.existsSync(file)) || null;
}

function resolvePythonBin() {
  if (process.env.QUANT_PYTHON && fs.existsSync(process.env.QUANT_PYTHON)) {
    return process.env.QUANT_PYTHON;
  }
  const bundled = resolveBundledPython();
  if (bundled) return bundled;
  const home = resolveDshHome();
  const venvBin =
    process.platform === "win32"
      ? path.join(home, "trading-venv", "Scripts", "python.exe")
      : path.join(home, "trading-venv", "bin", "python");
  if (fs.existsSync(venvBin)) return venvBin;
  return process.platform === "win32" ? "python" : "python3";
}

function runtimePathEntries() {
  const runtime = resolveRuntimeDir();
  if (!runtime) return [];
  return [
    path.join(runtime, "python"),
    path.join(runtime, "python", "bin"),
    path.join(runtime, "python", "Scripts"),
    path.join(runtime, "node"),
    path.join(runtime, "node", "bin"),
    path.join(runtime, "pi"),
  ].filter((dir) => fs.existsSync(dir));
}

function collectDiagnostics() {
  const platformDir = resolvePlatformDir();
  const pythonBin = resolvePythonBin();
  const bundledPi = resolveBundledPi();
  const piCheck = bundledPi
    ? { status: 0, stdout: bundledPi }
    : spawnSync(process.platform === "win32" ? "where" : "which", ["pi"], { encoding: "utf8" });
  const pyCheck = spawnSync(pythonBin, ["--version"], { encoding: "utf8" });
  return {
    baseUrl: BASE_URL,
    platformDir,
    platformExists: fs.existsSync(path.join(platformDir, "server", "run.py")),
    pythonBin,
    pythonOk: pyCheck.status === 0,
    pythonVersion: (pyCheck.stdout || pyCheck.stderr || "").trim(),
    piInstalled: piCheck.status === 0,
    piBin: (piCheck.stdout || "").trim(),
    bundledRuntime: Boolean(resolveRuntimeDir()),
    stderrTail: lastStderr.slice(-12),
  };
}

function buildSetupHtml(diag) {
  const esc = (s) =>
    String(s || "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  const row = (label, ok, detail) =>
    `<tr><td>${esc(label)}</td><td><span class="badge ${ok ? "ok" : "err"}">${ok ? "就绪" : "缺失"}</span></td><td><code>${esc(detail)}</code></td></tr>`;
  const logs = diag.stderrTail.length
    ? `<pre class="log">${esc(diag.stderrTail.join("\n"))}</pre>`
    : "";
  return `<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8" />
<title>Quant Brain Workbench · 首次启动自检</title>
<style>
  body { margin:0; background:#0e1117; color:#e6edf3; font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif; padding:40px; }
  .card { max-width:760px; margin:0 auto; background:#161b22; border:1px solid #30363d; border-radius:12px; padding:28px 32px; }
  h1 { margin:0 0 8px; font-size:20px; }
  p { color:#8b949e; font-size:13.5px; line-height:1.6; }
  table { width:100%; border-collapse:collapse; margin:18px 0; font-size:13px; }
  th, td { text-align:left; padding:8px 10px; border-bottom:1px solid #21262d; }
  code { background:#0d1117; padding:2px 6px; border-radius:4px; font-size:12px; color:#79c0ff; }
  .badge { display:inline-block; padding:2px 8px; border-radius:99px; font-size:11.5px; font-weight:600; }
  .badge.ok { background:#1b4721; color:#56d364; }
  .badge.err { background:#490202; color:#ff7b72; }
  pre.cmd, pre.log { background:#0d1117; border:1px solid #30363d; border-radius:8px; padding:12px 14px; font-size:12px; overflow:auto; color:#c9d1d9; }
  button { background:#238636; color:#fff; border:none; border-radius:8px; padding:9px 18px; font-size:13.5px; cursor:pointer; font-weight:600; }
  button:disabled { opacity:0.6; cursor:not-allowed; }
  #status { margin-left:12px; font-size:13px; color:#8b949e; }
</style></head><body>
<div class="card">
  <h1>本地量化工作台首次启动自检</h1>
  <p>未能连接到 <code>${esc(diag.baseUrl)}</code>。${
    diag.bundledRuntime
      ? "安装包已内嵌 Python、依赖和 Pi。请查看下方日志后重试。"
      : "请按下方检查项补齐运行环境，完成后点击「重新检测并启动」。"
  }</p>
  <table>
    <thead><tr><th>检查项</th><th>状态</th><th>路径 / 版本</th></tr></thead>
    <tbody>
      ${row("Python 运行环境", diag.pythonOk, `${diag.pythonBin} (${diag.pythonVersion || "未检出"})`)}
      ${row("量化后端代码", diag.platformExists, diag.platformDir)}
      ${row("Pi 单大脑 CLI", diag.piInstalled, diag.piBin || "安装包内未找到 Pi")}
    </tbody>
  </table>
  ${
    diag.bundledRuntime
      ? ""
      : `<p>推荐初始化命令（终端执行）：</p>
  <pre class="cmd">${
    process.platform === "win32"
      ? `python -m venv %USERPROFILE%\\.dsh\\trading-venv
%USERPROFILE%\\.dsh\\trading-venv\\Scripts\\pip install -r ${esc(path.join(diag.platformDir, "requirements.txt"))}`
      : `python3 -m venv ~/.dsh/trading-venv
~/.dsh/trading-venv/bin/pip install -r ${esc(path.join(diag.platformDir, "requirements.txt"))}`
  }
npm install -g @earendil-works/pi-coding-agent</pre>`
  }
  ${logs}
  <div style="margin-top:18px">
    <button id="retry">重新检测并启动</button>
    <span id="status"></span>
  </div>
</div>
<script>
  const btn = document.getElementById("retry");
  const st = document.getElementById("status");
  btn.addEventListener("click", async () => {
    btn.disabled = true;
    st.textContent = "正在尝试拉起本地量化工作台…";
    try {
      const res = await window.quantDesktop.retryStart();
      if (!res || !res.ok) {
        st.textContent = "仍未就绪，请检查上方输出。";
        btn.disabled = false;
      }
    } catch (e) {
      st.textContent = String(e);
      btn.disabled = false;
    }
  });
</script></body></html>`;
}

async function ensureBackendRunning() {
  if (await probeHealthz()) {
    return true;
  }
  lastStderr = [];
  const home = prepareLocalDataDirs();
  const platformDir = resolvePlatformDir();
  const pythonBin = resolvePythonBin();
  const pythonPath = pluginPythonPaths();
  const bundledPi = resolveBundledPi();
  const env = {
    ...process.env,
    DSH_HOME: home,
    QUANT_WORKBENCH_HOST: HOST,
    QUANT_WORKBENCH_PORT: String(PORT),
    TRADING_SERVICE_PORT: String(PORT),
  };
  const extraPath = runtimePathEntries();
  if (extraPath.length) {
    env.PATH = [...extraPath, process.env.PATH].filter(Boolean).join(path.delimiter);
  }
  if (bundledPi) {
    env.QUANT_PI_BIN = bundledPi;
  }
  if (pythonPath.length) {
    env.PYTHONPATH = [...pythonPath, process.env.PYTHONPATH].filter(Boolean).join(path.delimiter);
  }

  try {
    backendProc = spawn(pythonBin, ["-m", "server.run"], {
      cwd: platformDir,
      env,
      stdio: ["ignore", "pipe", "pipe"],
    });
  } catch (err) {
    lastStderr.push(String(err));
    return false;
  }
  spawnedByUs = true;

  if (backendProc.stderr) {
    backendProc.stderr.on("data", (chunk) => {
      const lines = String(chunk).split(/\r?\n/).filter(Boolean);
      lastStderr.push(...lines);
      if (lastStderr.length > 40) lastStderr = lastStderr.slice(-40);
    });
  }
  backendProc.on("error", (err) => {
    lastStderr.push(String(err));
    backendProc = null;
  });
  backendProc.on("exit", () => {
    backendProc = null;
  });

  const deadline = Date.now() + 30000;
  while (Date.now() < deadline) {
    if (await probeHealthz()) return true;
    if (!backendProc) break;
    await new Promise((r) => setTimeout(r, 400));
  }
  return false;
}

function stopBackendIfOwned() {
  if (spawnedByUs && backendProc && !backendProc.killed) {
    try {
      if (process.platform === "win32") {
        backendProc.kill();
      } else {
        backendProc.kill("SIGTERM");
      }
    } catch {
      /* ignore */
    }
    backendProc = null;
  }
}

function createWindow(ready) {
  mainWindow = new BrowserWindow({
    width: 1440,
    height: 920,
    minWidth: 1120,
    minHeight: 720,
    backgroundColor: "#0e1117",
    title: "Quant Brain Workbench — Pi 单大脑量化工作台",
    webPreferences: {
      preload: path.join(__dirname, "preload.js"),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
    },
  });

  mainWindow.webContents.setWindowOpenHandler(({ url }) => {
    if (/^https?:\/\//i.test(url) && !url.startsWith(BASE_URL)) {
      shell.openExternal(url);
      return { action: "deny" };
    }
    return { action: "allow" };
  });

  if (ready) {
    mainWindow.loadURL(START_URL);
  } else {
    const html = buildSetupHtml(collectDiagnostics());
    mainWindow.loadURL(`data:text/html;charset=utf-8,${encodeURIComponent(html)}`);
  }

  mainWindow.on("closed", () => {
    mainWindow = null;
  });
}

ipcMain.handle("quant:diagnostics", () => collectDiagnostics());
ipcMain.handle("quant:retry-start", async () => {
  const ok = await ensureBackendRunning();
  if (ok && mainWindow) {
    mainWindow.loadURL(START_URL);
  } else if (mainWindow) {
    const html = buildSetupHtml(collectDiagnostics());
    mainWindow.loadURL(`data:text/html;charset=utf-8,${encodeURIComponent(html)}`);
  }
  return { ok };
});

app.whenReady().then(async () => {
  const ready = await ensureBackendRunning();
  createWindow(ready);
  app.on("activate", () => {
    if (BrowserWindow.getAllWindows().length === 0) {
      ensureBackendRunning().then((ok) => createWindow(ok));
    }
  });
});

app.on("before-quit", () => {
  stopBackendIfOwned();
});

app.on("window-all-closed", () => {
  if (process.platform !== "darwin") {
    app.quit();
  }
});
