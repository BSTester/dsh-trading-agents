# Quant Brain Workbench — 独立桌面应用（Electron）

本目录提供与独立 Web 工作台（`platform/web-pro`）**同源共用界面**的跨平台桌面端外壳：
- 启动时自动探测 `http://127.0.0.1:8397/healthz`；若本地 FastAPI 工作台未运行，自动使用 `~/.dsh/trading-venv/bin/python` 拉起 `platform/server/run.py` 并在退出时清理自有子进程。
- 打开即直达「Pi 单大脑量化分析工作台」（`#/brain`），与浏览器访问独立 Web 保持 100% 一致的 8 维全量证据包、冲突矩阵、事后校准与风控确认卡片。

## 开发运行

```bash
# 1. 确保前端已构建
cd ../platform/web-pro && npm run build

# 2. 启动桌面应用
cd ../../desktop && npm install && npm start
```

## 打包安装包（macOS / Windows）

```bash
npm run dist:mac   # 生成 .dmg / .zip
npm run dist:win   # 生成 NSIS 安装包与便携版 .exe
```
