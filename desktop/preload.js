"use strict";

const { contextBridge, ipcRenderer } = require("electron");

const host = process.env.QUANT_WORKBENCH_HOST || "127.0.0.1";
const port = Number(process.env.QUANT_WORKBENCH_PORT || 8397);

contextBridge.exposeInMainWorld("quantDesktop", {
  isDesktop: true,
  platform: process.platform,
  workbenchUrl: `http://${host}:${port}`,
  retryStart: () => ipcRenderer.invoke("quant:retry-start"),
  getDiagnostics: () => ipcRenderer.invoke("quant:diagnostics"),
});
