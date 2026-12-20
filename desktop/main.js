"use strict";

const { app, BrowserWindow, dialog, shell } = require("electron");
const { spawn } = require("node:child_process");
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

function resolvePlatformDir() {
  if (app.isPackaged) {
    const packaged = path.join(process.resourcesPath, "platform");
    if (fs.existsSync(packaged)) return packaged;
  }
  return path.resolve(__dirname, "..", "platform");
}

function resolvePythonBin() {
  if (process.env.QUANT_PYTHON && fs.existsSync(process.env.QUANT_PYTHON)) {
    return process.env.QUANT_PYTHON;
  }
  const home = process.env.DSH_HOME || path.join(os.homedir(), ".dsh");
  const venvBin =
    process.platform === "win32"
      ? path.join(home, "trading-venv", "Scripts", "python.exe")
      : path.join(home, "trading-venv", "bin", "python");
  if (fs.existsSync(venvBin)) return venvBin;
  return process.platform === "win32" ? "python" : "python3";
}

async function ensureBackendRunning() {
  if (await probeHealthz()) {
    return true;
  }
  const platformDir = resolvePlatformDir();
  const pythonBin = resolvePythonBin();
  const env = {
    ...process.env,
    QUANT_WORKBENCH_HOST: HOST,
    QUANT_WORKBENCH_PORT: String(PORT),
  };

  backendProc = spawn(pythonBin, ["-m", "server.run"], {
    cwd: platformDir,
    env,
    stdio: ["ignore", "pipe", "pipe"],
  });
  spawnedByUs = true;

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
      backendProc.kill("SIGTERM");
    } catch {
      /* ignore */
    }
    backendProc = null;
  }
}

function createWindow() {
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

  mainWindow.loadURL(START_URL);
  mainWindow.on("closed", () => {
    mainWindow = null;
  });
}

app.whenReady().then(async () => {
  const ready = await ensureBackendRunning();
  if (!ready) {
    dialog.showErrorBox(
      "本地量化工作台启动失败",
      `无法在 ${BASE_URL} 启动或连接本地 FastAPI 工作台。\n\n` +
        "请确认已安装 Python 虚拟环境（~/.dsh/trading-venv），或手动运行：\n" +
        "cd platform && ~/.dsh/trading-venv/bin/python -m server.run",
    );
    app.quit();
    return;
  }
  createWindow();
  app.on("activate", () => {
    if (BrowserWindow.getAllWindows().length === 0) createWindow();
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
