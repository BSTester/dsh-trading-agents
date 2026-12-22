"""Pi 单大脑运行时（``BrainAdapter`` + ``PiBrainAdapter`` + ``ClaudeCodeAdapter`` 预留）。

用 `pi.dev`（``@earendil-works/pi-coding-agent``）替代 DeepSeek Harness 作为独立 Web /
桌面应用的统一 AI 综合分析大脑：

  * **多订阅 + 多 API 原生统一**：通过 ``pi auth check --provider <id> --json`` 如实探测
    ChatGPT 订阅（``openai`` / ``openai-codex``）、Google AI Ultra 订阅（``google-ai-ultra``）、
    Claude（``anthropic``）、Gemini API（``google``）、GitHub Copilot、xAI/Grok、DeepSeek、
    Kimi、Qwen、OpenRouter 等就绪状态（绝不回显任何 token/key）；
  * **双层安全边界**：启动 ``pi --mode rpc`` 时强制带 ``--no-builtin-tools`` 关闭内置
    ``read/write/edit/bash``，同时加载 ``platform/pi-brain/extensions/quant-safety.ts``
    单调拦截本地命令/改文件、富途实盘下单与实盘模式；对话经 ``/mcp/chat`` 读取工作台
    全部数据并执行本地模拟盘操作；
  * **证据先行的单大脑分析（``/api/v3/brain/pi/analyze``）**：先跑确定性 8 维并发聚合
    ``v3_dossier.build_dossier``；若 Pi 有已鉴权模型则把完整证据包 + 冲突矩阵送入单大脑做
    综合研判与反向证伪；若尚未登录任何 AI 账户，则原样返回真实 8 维证据包并明确告知
    ``brain_ready: false`` 与登录指引——绝不编造 AI 结论。
"""
from __future__ import annotations

import asyncio
import json
import os
import queue
import re
import shutil
import subprocess
import threading
import time
import uuid
from abc import ABC, abstractmethod
from datetime import datetime, timezone
from pathlib import Path

from fastapi import Request
from fastapi.responses import JSONResponse, StreamingResponse

from server import paper_autotrade, store_access, v3_calibration, v3_dossier

__all__ = [
    "BrainAdapter",
    "ClaudeCodeAdapter",
    "PROVIDER_CATALOG",
    "PiBrainAdapter",
    "PiRpcRuntime",
    "build_analysis_prompt",
    "ensure_pi_mcp_config",
    "extract_structured_decision",
    "get_adapter",
    "load_brain_config",
    "publish_pi_report",
    "register",
    "save_brain_config",
]

PLATFORM_DIR = Path(__file__).resolve().parent.parent
REPO_DIR = PLATFORM_DIR.parent
PI_BRAIN_DIR = PLATFORM_DIR / "pi-brain"
SAFETY_EXTENSION = PI_BRAIN_DIR / "extensions" / "quant-safety.ts"
SYSTEM_PROMPT_FILE = PI_BRAIN_DIR / "SYSTEM.md"
QUANT_SKILL_FILE = REPO_DIR / "skills" / "quant-analysis" / "SKILL.md"
CONFIG_FILENAME = "pi-brain.json"

#: 支持的主流 AI 订阅与 API Provider 清单（只做就绪探测与登录命令提示，绝不触碰/回显凭据值）
PROVIDER_CATALOG = (
    {
        "id": "openai",
        "label": "OpenAI / ChatGPT 订阅（Sign in with ChatGPT 或 API Key）",
        "auth_type": "subscription_or_api",
        "login_cmd": "pi auth login openai",
        "env_var": "OPENAI_API_KEY",
    },
    {
        "id": "openai-codex",
        "label": "ChatGPT Codex 订阅（Plus / Pro / Business）",
        "auth_type": "subscription",
        "login_cmd": "pi auth login openai-codex",
        "env_var": None,
    },
    {
        "id": "google-ai-ultra",
        "label": "Google AI Ultra 订阅（Gemini 第三方试点，7 天续登）",
        "auth_type": "subscription",
        "login_cmd": "pi auth login google-ai-ultra",
        "env_var": None,
    },
    {
        "id": "google",
        "label": "Google Gemini API（AI Studio）",
        "auth_type": "api_key",
        "login_cmd": "pi auth login google --api-key",
        "env_var": "GEMINI_API_KEY",
    },
    {
        "id": "anthropic",
        "label": "Anthropic Claude（API Key 或订阅 Extra Usage）",
        "auth_type": "subscription_or_api",
        "login_cmd": "pi auth login anthropic",
        "env_var": "ANTHROPIC_API_KEY",
    },
    {
        "id": "github-copilot",
        "label": "GitHub Copilot 订阅",
        "auth_type": "subscription",
        "login_cmd": "pi auth login github-copilot",
        "env_var": None,
    },
    {
        "id": "deepseek",
        "label": "DeepSeek API",
        "auth_type": "api_key",
        "login_cmd": "pi auth login deepseek --api-key",
        "env_var": "DEEPSEEK_API_KEY",
    },
    {
        "id": "xai",
        "label": "xAI / SuperGrok 订阅或 API",
        "auth_type": "subscription_or_api",
        "login_cmd": "pi auth login xai",
        "env_var": "XAI_API_KEY",
    },
    {
        "id": "kimi-coding",
        "label": "Kimi Code 订阅 / API",
        "auth_type": "subscription_or_api",
        "login_cmd": "pi auth login kimi-coding",
        "env_var": None,
    },
    {
        "id": "qwen-token-plan",
        "label": "Qwen Token Plan",
        "auth_type": "api_key",
        "login_cmd": "pi auth login qwen-token-plan --api-key",
        "env_var": None,
    },
    {
        "id": "openrouter",
        "label": "OpenRouter（多模型聚合）",
        "auth_type": "subscription_or_api",
        "login_cmd": "pi auth login openrouter",
        "env_var": "OPENROUTER_API_KEY",
    },
)

DEFAULT_CONFIG = {
    "adapter": "pi",
    "provider": "",
    "model": "",
    "thinking": "medium",
    "default_depth": "full",
    "pi_bin": "",
    "agent_dir": "",
    "timeout_seconds": 180,
}

VALID_THINKING = ("off", "minimal", "low", "medium", "high", "xhigh", "max")


def _utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def config_path(home):
    return Path(str(home)) / CONFIG_FILENAME


def load_brain_config(home):
    cfg = dict(DEFAULT_CONFIG)
    path = config_path(home)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            for key in DEFAULT_CONFIG:
                if key in raw and raw[key] is not None:
                    cfg[key] = raw[key]
    except (FileNotFoundError, OSError, ValueError):
        pass
    return cfg


def save_brain_config(home, patch):
    if not isinstance(patch, dict):
        return {"ok": False, "error": {"code": "pi-brain/bad-config", "message": "配置体需为 JSON 对象"}}
    cfg = load_brain_config(home)
    if "adapter" in patch and patch["adapter"] not in ("pi", "claude-code"):
        return {"ok": False, "error": {"code": "pi-brain/bad-adapter", "message": "adapter 需为 pi 或 claude-code"}}
    if "thinking" in patch and patch["thinking"] not in VALID_THINKING:
        return {"ok": False, "error": {
            "code": "pi-brain/bad-thinking",
            "message": f"thinking 需为 {', '.join(VALID_THINKING)} 之一",
        }}
    if "default_depth" in patch and patch["default_depth"] not in v3_dossier.DEPTHS:
        return {"ok": False, "error": {"code": "pi-brain/bad-depth", "message": "default_depth 需为 quick 或 full"}}
    if "timeout_seconds" in patch:
        try:
            t = int(patch["timeout_seconds"])
            if not (10 <= t <= 900):
                raise ValueError("out of range")
            cfg["timeout_seconds"] = t
        except (TypeError, ValueError):
            return {"ok": False, "error": {"code": "pi-brain/bad-timeout", "message": "timeout_seconds 需在 10..900 之间"}}

    for key in ("adapter", "provider", "model", "thinking", "default_depth", "pi_bin", "agent_dir"):
        if key in patch and patch[key] is not None:
            cfg[key] = str(patch[key]).strip()

    path = config_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return {"ok": True, "config": cfg, "source": str(path), "as_of": _utc_now()}


def _read_workbench_token(home) -> str | None:
    for candidate in (Path(str(home)) / "trading-token", Path.home() / ".dsh" / "trading-token"):
        try:
            tok = candidate.read_text(encoding="utf-8").strip()
            if tok:
                return tok
        except OSError:
            continue
    return None


def _resolve_pi_agent_dir(config: dict | None = None) -> Path:
    cfg = config or {}
    if cfg.get("agent_dir"):
        return Path(str(cfg["agent_dir"])).expanduser()
    env_dir = os.environ.get("PI_CODING_AGENT_DIR")
    if env_dir:
        return Path(env_dir).expanduser()
    return Path.home() / ".pi" / "agent"


def ensure_pi_mcp_config(home, config: dict | None = None, *, base_url: str | None = None) -> dict:
    """安全同步 Pi 用户级 ``mcp.json``，仅 upsert 对话面而不改动用户既有 MCP 项。"""
    agent_dir = _resolve_pi_agent_dir(config)
    mcp_file = agent_dir / "mcp.json"
    platform_url = (base_url or os.environ.get("QUANT_PLATFORM_URL") or "http://127.0.0.1:8397").rstrip("/")
    entry: dict = {
        "url": f"{platform_url}/mcp/chat",
        "description": "Quant Platform V3 Agent 对话面（工作台全部只读数据 + 本地模拟盘操作；禁止富途实盘与凭据写入）",
    }
    if _read_workbench_token(home):
        # 仅写入环境变量占位符，绝不把明文 token 写入 mcp.json
        entry["headers"] = {"Authorization": "Bearer ${QUANT_WORKBENCH_TOKEN}"}

    existing: dict = {}
    try:
        if mcp_file.is_file():
            loaded = json.loads(mcp_file.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing = loaded
    except (OSError, ValueError):
        existing = {}

    servers = existing.get("mcpServers")
    if not isinstance(servers, dict):
        servers = {}
    else:
        servers = dict(servers)
    servers.pop("quant-platform-ro", None)
    servers["quant-platform-chat"] = entry
    merged = {**existing, "mcpServers": servers}

    try:
        mcp_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = mcp_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(merged, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, mcp_file)
        return {"ok": True, "path": str(mcp_file), "url": entry["url"], "has_token_header": "headers" in entry}
    except OSError as error:
        return {"ok": False, "path": str(mcp_file), "url": entry["url"], "error": str(error)[:200]}


class BrainAdapter(ABC):
    """极薄的 AI 大脑适配接口：默认实现为 Pi，可平滑扩展本机 Claude Code 等通道。"""

    name: str = "base"

    @abstractmethod
    def status(self, *, check_providers: bool = True) -> dict:
        raise NotImplementedError

    @abstractmethod
    def list_models(self) -> dict:
        raise NotImplementedError

    @abstractmethod
    def run_prompt(self, message: str, *, session_id: str | None = None,
                   streaming_behavior: str | None = None, timeout: float | None = None) -> dict:
        raise NotImplementedError

    def stream_prompt(self, message: str, *, session_id: str | None = None,
                      streaming_behavior: str | None = None, timeout: float | None = None):
        """默认流式实现：委托 ``run_prompt`` 并在结束时产出一个 result 事件。"""
        result = self.run_prompt(
            message,
            session_id=session_id,
            streaming_behavior=streaming_behavior,
            timeout=timeout,
        )
        yield {"type": "result", **result}

    @abstractmethod
    def abort(self) -> dict:
        raise NotImplementedError

    @abstractmethod
    def stop(self) -> None:
        raise NotImplementedError


class PiRpcRuntime:
    """严格 LF 分帧的 ``pi --mode rpc`` 长驻子进程封装。"""

    def __init__(
        self,
        *,
        pi_bin: str,
        home: str,
        config: dict,
        spawn=None,
    ):
        self.pi_bin = pi_bin
        self.home = str(home)
        self.config = dict(config)
        self._spawn = spawn
        self._proc = None
        self._lock = threading.Lock()
        self._pending: dict[str, tuple[threading.Event, dict]] = {}
        self._events: list[dict] = []
        self._events_cond = threading.Condition()
        self._subscribers: set[queue.Queue] = set()
        self._stderr_tail: list[str] = []
        self._running = False
        self._last_error: str | None = None

    def build_argv(self):
        argv = [self.pi_bin, "--mode", "rpc", "--no-builtin-tools"]
        session_dir = Path(self.home) / "pi-sessions"
        session_dir.mkdir(parents=True, exist_ok=True)
        argv.extend(["--session-dir", str(session_dir)])
        if self.config.get("agent_dir"):
            argv.extend(["--agent-dir", str(self.config["agent_dir"])])
        if SYSTEM_PROMPT_FILE.is_file():
            argv.extend(["--system-prompt", SYSTEM_PROMPT_FILE.read_text(encoding="utf-8")])
        if SAFETY_EXTENSION.is_file():
            argv.extend(["--no-extensions", "-e", str(SAFETY_EXTENSION)])
        else:
            argv.append("--no-extensions")
        if QUANT_SKILL_FILE.is_file():
            argv.extend(["--no-skills", "--skill", str(QUANT_SKILL_FILE)])
        else:
            argv.append("--no-skills")
        argv.append("--no-context-files")
        if self.config.get("provider") and self.config.get("model"):
            argv.extend(["--provider", str(self.config["provider"]), "--model", str(self.config["model"])])
        elif self.config.get("model"):
            argv.extend(["--model", str(self.config["model"])])
        if self.config.get("thinking"):
            argv.extend(["--thinking", str(self.config["thinking"])])
        return argv

    def is_alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def start(self):
        with self._lock:
            if self.is_alive():
                return True
            if self._spawn is None:
                ensure_pi_mcp_config(self.home, self.config)
            argv = self.build_argv()
            env = dict(os.environ)
            env.setdefault("QUANT_PLATFORM_URL", "http://127.0.0.1:8397")
            token = _read_workbench_token(self.home)
            if token:
                env["QUANT_WORKBENCH_TOKEN"] = token
            try:
                if self._spawn is not None:
                    self._proc = self._spawn(argv, env)
                else:
                    self._proc = subprocess.Popen(
                        argv,
                        stdin=subprocess.PIPE,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        env=env,
                        bufsize=0,
                    )
            except OSError as error:
                self._last_error = f"启动 pi 失败：{error}"
                return False
            self._running = True
            self._last_error = None
            threading.Thread(target=self._read_stdout, name="pi-rpc-stdout", daemon=True).start()
            threading.Thread(target=self._read_stderr, name="pi-rpc-stderr", daemon=True).start()
            return True

    def _read_stderr(self):
        stream = getattr(self._proc, "stderr", None)
        if stream is None:
            return
        try:
            for raw in iter(stream.readline, b""):
                line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                if line:
                    self._stderr_tail.append(line)
                    if len(self._stderr_tail) > 40:
                        self._stderr_tail = self._stderr_tail[-40:]
        except Exception:  # noqa: BLE001
            pass

    def _read_stdout(self):
        stream = getattr(self._proc, "stdout", None)
        if stream is None:
            return
        buf = bytearray()
        try:
            while True:
                chunk = stream.read(4096)
                if not chunk:
                    break
                buf.extend(chunk)
                while True:
                    idx = buf.find(b"\n")
                    if idx < 0:
                        break
                    raw_line = bytes(buf[:idx]).rstrip(b"\r")
                    del buf[: idx + 1]
                    if not raw_line:
                        continue
                    try:
                        record = json.loads(raw_line.decode("utf-8"))
                    except (UnicodeDecodeError, ValueError):
                        continue
                    self._handle_record(record)
        except Exception as error:  # noqa: BLE001
            self._last_error = f"stdout 读取异常：{error}"
        finally:
            self._running = False
            exit_event = {"type": "_process_exited", "code": self._proc.poll() if self._proc else None}
            with self._events_cond:
                self._events.append(exit_event)
                for sub in list(self._subscribers):
                    sub.put(exit_event)
                self._events_cond.notify_all()
            with self._lock:
                for ev, slot in self._pending.values():
                    slot["error"] = "pi 子进程已退出"
                    ev.set()

    def _handle_record(self, record):
        if not isinstance(record, dict):
            return
        if record.get("type") == "response" and record.get("id"):
            req_id = str(record["id"])
            with self._lock:
                entry = self._pending.get(req_id)
            if entry is not None:
                ev, slot = entry
                slot["response"] = record
                ev.set()
                return
        with self._events_cond:
            self._events.append(record)
            if len(self._events) > 500:
                self._events = self._events[-500:]
            for sub in list(self._subscribers):
                sub.put(record)
            self._events_cond.notify_all()

    def send_command(self, payload: dict, *, timeout: float = 20.0) -> dict:
        if not self.is_alive() and not self.start():
            return {"ok": False, "error": {"code": "pi-brain/spawn-failed", "message": self._last_error or "无法启动 pi"}}
        req_id = str(payload.get("id") or f"req-{uuid.uuid4().hex[:10]}")
        cmd = dict(payload)
        cmd["id"] = req_id
        ev = threading.Event()
        slot: dict = {}
        with self._lock:
            self._pending[req_id] = (ev, slot)
            try:
                line = (json.dumps(cmd, ensure_ascii=False) + "\n").encode("utf-8")
                self._proc.stdin.write(line)
                self._proc.stdin.flush()
            except Exception as error:  # noqa: BLE001
                self._pending.pop(req_id, None)
                return {"ok": False, "error": {"code": "pi-brain/write-failed", "message": str(error)}}

        try:
            if not ev.wait(timeout=timeout):
                return {"ok": False, "error": {"code": "pi-brain/rpc-timeout", "message": f"RPC 命令 {cmd.get('type')} 超时（{timeout}s）"}}
            if "error" in slot:
                return {"ok": False, "error": {"code": "pi-brain/process-exited", "message": slot["error"]}}
            resp = slot.get("response") or {}
            if not resp.get("success"):
                return {"ok": False, "error": {"code": "pi-brain/rpc-error", "message": str(resp.get("error") or "RPC 命令失败")}}
            return {"ok": True, "data": resp.get("data")}
        finally:
            with self._lock:
                self._pending.pop(req_id, None)

    def stream_turn(self, message: str, *, streaming_behavior: str | None = None, timeout: float = 180.0):
        """逐事件实时产出 Pi RPC 流式输出（text_delta / tool_start / tool_end / result）。"""
        sub: queue.Queue = queue.Queue()
        with self._events_cond:
            self._subscribers.add(sub)
        try:
            cmd = {"type": "prompt", "message": message}
            if streaming_behavior in ("steer", "followUp"):
                cmd["streamingBehavior"] = streaming_behavior
            accepted = self.send_command(cmd, timeout=20.0)
            if not accepted.get("ok"):
                yield {"type": "result", **accepted}
                return
            disposition = ((accepted.get("data") or {}).get("disposition")) if isinstance(accepted.get("data"), dict) else None
            if disposition == "handled":
                yield {"type": "result", "ok": True, "disposition": "handled", "answer": "", "events": [], "tool_calls": []}
                return

            deadline = time.monotonic() + float(timeout)
            collected = []
            text_parts = []
            tool_calls = []
            settled = False
            error_msg = None

            while time.monotonic() < deadline:
                rem = max(0.05, min(0.5, deadline - time.monotonic()))
                try:
                    ev = sub.get(timeout=rem)
                except queue.Empty:
                    continue
                collected.append(ev)
                etype = ev.get("type")
                if etype == "message_update":
                    delta = ev.get("assistantMessageEvent") or {}
                    if delta.get("type") == "text_delta" and isinstance(delta.get("delta"), str):
                        text_parts.append(delta["delta"])
                        yield {"type": "text_delta", "delta": delta["delta"]}
                elif etype == "message_end":
                    msg = ev.get("message") or {}
                    if msg.get("role") == "assistant" and not text_parts:
                        for blk in (msg.get("content") or []):
                            if isinstance(blk, dict) and blk.get("type") == "text" and blk.get("text"):
                                text_parts.append(blk["text"])
                                yield {"type": "text_delta", "delta": blk["text"]}
                    if msg.get("stopReason") == "error" and msg.get("errorMessage"):
                        error_msg = str(msg.get("errorMessage"))
                elif etype == "tool_execution_start":
                    tc = {"name": ev.get("toolName"), "toolCallId": ev.get("toolCallId")}
                    tool_calls.append(tc)
                    yield {"type": "tool_start", "tool": tc["name"], "toolCallId": tc["toolCallId"]}
                elif etype == "tool_execution_end":
                    yield {
                        "type": "tool_end",
                        "tool": ev.get("toolName"),
                        "toolCallId": ev.get("toolCallId"),
                        "isError": bool(ev.get("isError")),
                    }
                elif etype in ("agent_settled", "agent_end"):
                    if etype == "agent_settled":
                        settled = True
                        break
                elif etype == "_process_exited":
                    error_msg = f"pi 子进程提前退出（exit={ev.get('code')}）"
                    settled = True
                    break

            if not settled:
                self.send_command({"type": "abort"}, timeout=5.0)
                yield {
                    "type": "result",
                    "ok": False,
                    "error": {"code": "pi-brain/turn-timeout", "message": f"推理超过 {timeout}s 上限已中止"},
                    "partial_answer": "".join(text_parts),
                    "tool_calls": tool_calls,
                }
                return
            if error_msg and not text_parts:
                yield {
                    "type": "result",
                    "ok": False,
                    "error": {"code": "pi-brain/agent-error", "message": error_msg},
                    "tool_calls": tool_calls,
                }
                return
            yield {
                "type": "result",
                "ok": True,
                "disposition": disposition or "started",
                "answer": "".join(text_parts).strip(),
                "tool_calls": tool_calls,
                "event_count": len(collected),
            }
        finally:
            with self._events_cond:
                self._subscribers.discard(sub)

    def run_turn(self, message: str, *, streaming_behavior: str | None = None, timeout: float = 180.0) -> dict:
        final = None
        for ev in self.stream_turn(message, streaming_behavior=streaming_behavior, timeout=timeout):
            if ev.get("type") == "result":
                final = {k: v for k, v in ev.items() if k != "type"}
        return final or {"ok": False, "error": {"code": "pi-brain/empty-stream", "message": "未收到最终响应"}}

    def stop(self):
        with self._lock:
            proc = self._proc
            self._proc = None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3.0)
            except Exception:  # noqa: BLE001
                try:
                    proc.kill()
                    proc.wait(timeout=1.0)
                except Exception:  # noqa: BLE001
                    pass
        if proc is not None:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except Exception:  # noqa: BLE001
                        pass


class PiBrainAdapter(BrainAdapter):
    """默认大脑：基于 ``@earendil-works/pi-coding-agent``。"""

    name = "pi"

    def __init__(self, home: str, *, spawn=None, runner=None):
        self.home = str(home)
        self._spawn = spawn
        self._runner = runner
        self._runtime: PiRpcRuntime | None = None
        self._lock = threading.Lock()

    def resolve_bin(self) -> str | None:
        cfg = load_brain_config(self.home)
        custom = cfg.get("pi_bin") or os.environ.get("QUANT_PI_BIN") or ""
        if custom:
            found = shutil.which(custom) or (custom if os.path.isfile(custom) else None)
            return found
        return shutil.which("pi")

    def _run_cli(self, args: list[str], *, timeout: float = 8.0) -> tuple[int, str, str]:
        if self._runner is not None:
            return self._runner(args, timeout)
        try:
            proc = subprocess.run(
                args,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
            return proc.returncode, proc.stdout or "", proc.stderr or ""
        except (OSError, subprocess.TimeoutExpired) as error:
            return -1, "", str(error)

    def _ensure_runtime(self) -> PiRpcRuntime | None:
        pi_bin = self.resolve_bin()
        if not pi_bin:
            return None
        cfg = load_brain_config(self.home)
        with self._lock:
            if self._runtime is not None and self._runtime.is_alive():
                return self._runtime
            self._runtime = PiRpcRuntime(pi_bin=pi_bin, home=self.home, config=cfg, spawn=self._spawn)
            return self._runtime

    def check_providers(self, pi_bin: str | None = None) -> list[dict]:
        """探测主流头部 AI 订阅与 API Provider 的就绪状态（只读，绝不回显密钥）。"""
        binary = pi_bin or self.resolve_bin()
        out = []
        for item in PROVIDER_CATALOG:
            row = {
                "id": item["id"],
                "label": item["label"],
                "auth_type": item["auth_type"],
                "login_cmd": item["login_cmd"],
                "env_var": item["env_var"],
                "status": "unavailable",
                "ready": False,
                "reason": "pi CLI 未安装",
            }
            if binary:
                code, stdout, stderr = self._run_cli(
                    [binary, "auth", "check", "--provider", item["id"], "--json", "--no-refresh"],
                    timeout=5.0,
                )
                parsed = None
                for line in stdout.splitlines():
                    line = line.strip()
                    if line.startswith("{"):
                        try:
                            parsed = json.loads(line)
                            break
                        except ValueError:
                            pass
                if isinstance(parsed, dict):
                    st = str(parsed.get("status") or ("ready" if code == 0 else "not_ready"))
                    row["status"] = st
                    row["ready"] = st == "ready"
                    row["reason"] = parsed.get("reason") or ("已就绪" if row["ready"] else "未登录或未配置")
                else:
                    row["status"] = "ready" if code == 0 else "not_ready"
                    row["ready"] = code == 0
                    row["reason"] = (stderr or stdout or "检查失败").strip()[:160]
            out.append(row)
        return out

    def status(self, *, check_providers: bool = True) -> dict:
        cfg = load_brain_config(self.home)
        pi_bin = self.resolve_bin()
        version = None
        if pi_bin:
            code, stdout, _ = self._run_cli([pi_bin, "--version"], timeout=5.0)
            if code == 0:
                version = stdout.strip().splitlines()[0] if stdout.strip() else None

        if check_providers:
            providers = self.check_providers(pi_bin)
        else:
            providers = [
                {
                    "id": item["id"],
                    "label": item["label"],
                    "auth_type": item["auth_type"],
                    "login_cmd": item["login_cmd"],
                    "env_var": item["env_var"],
                    "status": "unchecked",
                    "ready": False,
                    "reason": "未探测（check_providers=false）",
                }
                for item in PROVIDER_CATALOG
            ]
        ready_providers = [p["id"] for p in providers if p.get("ready")]

        rpc_state = None
        if pi_bin and self._runtime is not None and self._runtime.is_alive():
            st = self._runtime.send_command({"type": "get_state"}, timeout=5.0)
            if st.get("ok"):
                rpc_state = st.get("data")

        mcp_info = None
        if pi_bin and self._runner is None:
            mcp_info = ensure_pi_mcp_config(self.home, cfg)

        claude_adapter = ClaudeCodeAdapter(home=self.home)
        return {
            "ok": True,
            "adapter": self.name,
            "installed": bool(pi_bin),
            "pi_bin": pi_bin,
            "version": version,
            "rpc_alive": bool(self._runtime and self._runtime.is_alive()),
            "rpc_state": rpc_state,
            "brain_ready": bool(pi_bin and ready_providers),
            "ready_providers": ready_providers,
            "providers": providers,
            "config": cfg,
            "safety": {
                "builtin_tools_disabled": True,
                "extension": str(SAFETY_EXTENSION),
                "extension_present": SAFETY_EXTENSION.is_file(),
                "mcp_surface": "/mcp/chat",
                "mcp_config": mcp_info,
                "multi_agent_debate": False,
            },
            "optional_adapters": {
                "claude_code": claude_adapter.status(check_providers=False),
            },
            "source": "platform/pi_brain",
            "as_of": _utc_now(),
        }

    def list_models(self) -> dict:
        rt = self._ensure_runtime()
        if rt is None:
            return {"ok": False, "error": {"code": "pi-brain/not-installed", "message": "未找到 pi 命令，请先安装 @earendil-works/pi-coding-agent"}}
        res = rt.send_command({"type": "get_available_models"}, timeout=15.0)
        if not res.get("ok"):
            return res
        models = ((res.get("data") or {}).get("models")) if isinstance(res.get("data"), dict) else []
        return {
            "ok": True,
            "models": models or [],
            "count": len(models or []),
            "source": "pi --mode rpc get_available_models",
            "as_of": _utc_now(),
        }

    def run_prompt(self, message: str, *, session_id: str | None = None,
                   streaming_behavior: str | None = None, timeout: float | None = None) -> dict:
        del session_id
        rt = self._ensure_runtime()
        if rt is None:
            return {"ok": False, "error": {"code": "pi-brain/not-installed", "message": "未找到 pi 命令"}}
        cfg = load_brain_config(self.home)
        budget = float(timeout or cfg.get("timeout_seconds") or 180)
        return rt.run_turn(message, streaming_behavior=streaming_behavior, timeout=budget)

    def stream_prompt(self, message: str, *, session_id: str | None = None,
                      streaming_behavior: str | None = None, timeout: float | None = None):
        del session_id
        rt = self._ensure_runtime()
        if rt is None:
            yield {"type": "result", "ok": False, "error": {"code": "pi-brain/not-installed", "message": "未找到 pi 命令"}}
            return
        cfg = load_brain_config(self.home)
        budget = float(timeout or cfg.get("timeout_seconds") or 180)
        yield from rt.stream_turn(message, streaming_behavior=streaming_behavior, timeout=budget)

    def abort(self) -> dict:
        if self._runtime is None or not self._runtime.is_alive():
            return {"ok": True, "aborted": False, "note": "当前无运行中的 Pi RPC 会话"}
        res = self._runtime.send_command({"type": "abort"}, timeout=5.0)
        return {"ok": bool(res.get("ok")), "aborted": bool(res.get("ok")), "error": res.get("error")}

    def stop(self) -> None:
        with self._lock:
            rt = self._runtime
            self._runtime = None
        if rt is not None:
            rt.stop()


class ClaudeCodeAdapter(BrainAdapter):
    """可选扩展适配器：调用本机未修改的官方 Claude Code CLI（只读无写工具边界）。"""

    name = "claude-code"

    def __init__(self, home: str = "", *, runner=None):
        self.home = str(home)
        self._runner = runner
        self._proc = None
        self._lock = threading.Lock()

    def resolve_bin(self) -> str | None:
        return shutil.which("claude")

    def status(self, *, check_providers: bool = True) -> dict:
        del check_providers
        binary = self.resolve_bin()
        cfg = load_brain_config(self.home) if self.home else dict(DEFAULT_CONFIG)
        return {
            "ok": True,
            "adapter": self.name,
            "installed": bool(binary),
            "claude_bin": binary,
            "brain_ready": bool(binary),
            "ready_providers": ["anthropic-claude-code"] if binary else [],
            "providers": [{
                "id": "anthropic-claude-code",
                "label": "本机官方 Claude Code CLI（Pro / Max 订阅额度）",
                "auth_type": "subscription",
                "login_cmd": "claude login",
                "env_var": None,
                "status": "ready" if binary else "unavailable",
                "ready": bool(binary),
                "reason": "已检测到本机 claude CLI" if binary else "未安装 claude CLI",
            }],
            "config": cfg,
            "safety": {
                "builtin_tools_disabled": True,
                "disallowed_tools": ["Bash", "Edit", "Write", "NotebookEdit"],
                "mcp_surface": "/mcp/chat",
                "multi_agent_debate": False,
            },
            "note": "可选通道：使用本机未修改的官方 Claude Code CLI 执行无写工具只读研判。",
            "source": "platform/pi_brain（ClaudeCodeAdapter）",
            "as_of": _utc_now(),
        }

    def list_models(self) -> dict:
        return {
            "ok": True,
            "models": [
                {"provider": "anthropic", "id": "claude-sonnet-4-5", "name": "Claude Sonnet 4.5 (via Claude Code)"},
                {"provider": "anthropic", "id": "claude-opus-4-1", "name": "Claude Opus 4.1 (via Claude Code)"},
            ],
            "count": 2,
            "source": "claude-code/adapter",
            "as_of": _utc_now(),
        }

    def run_prompt(self, message: str, *, session_id: str | None = None,
                   streaming_behavior: str | None = None, timeout: float | None = None) -> dict:
        del session_id, streaming_behavior
        binary = self.resolve_bin()
        if not binary and self._runner is None:
            return {"ok": False, "error": {"code": "claude-code/not-installed", "message": "未找到本机 claude 命令"}}
        cfg = load_brain_config(self.home) if self.home else dict(DEFAULT_CONFIG)
        budget = float(timeout or cfg.get("timeout_seconds") or 180)
        argv = [
            binary or "claude",
            "-p",
            message,
            "--output-format",
            "json",
            "--disallowedTools",
            "Bash,Edit,Write,NotebookEdit",
        ]
        if SYSTEM_PROMPT_FILE.is_file():
            argv.extend(["--append-system-prompt", SYSTEM_PROMPT_FILE.read_text(encoding="utf-8")])
        if cfg.get("model"):
            argv.extend(["--model", str(cfg["model"])])

        if self._runner is not None:
            code, stdout, stderr = self._runner(argv, budget)
        else:
            try:
                proc = subprocess.Popen(
                    argv,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )
                with self._lock:
                    self._proc = proc
                stdout, stderr = proc.communicate(timeout=budget)
                code = proc.returncode
            except subprocess.TimeoutExpired:
                self.abort()
                return {"ok": False, "error": {"code": "claude-code/timeout", "message": f"Claude Code 超时（{budget}s）"}}
            except OSError as error:
                return {"ok": False, "error": {"code": "claude-code/spawn-failed", "message": str(error)[:240]}}
            finally:
                with self._lock:
                    self._proc = None

        if code != 0:
            return {
                "ok": False,
                "error": {"code": "claude-code/failed", "message": (stderr or stdout or f"exit={code}").strip()[:300]},
            }
        answer = stdout.strip()
        try:
            parsed = json.loads(answer)
            if isinstance(parsed, dict):
                if parsed.get("is_error"):
                    return {
                        "ok": False,
                        "error": {"code": "claude-code/error", "message": str(parsed.get("result") or "Claude Code 返回错误")},
                    }
                if isinstance(parsed.get("result"), str):
                    answer = parsed["result"].strip()
        except ValueError:
            pass
        return {"ok": True, "disposition": "completed", "answer": answer, "tool_calls": [], "event_count": 1}

    def abort(self) -> dict:
        with self._lock:
            proc = self._proc
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                return {"ok": True, "aborted": True}
            except OSError:
                return {"ok": False, "aborted": False}
        return {"ok": True, "aborted": False}

    def stop(self) -> None:
        self.abort()


_ADAPTERS: dict[tuple[str, str], BrainAdapter] = {}
_ADAPTERS_LOCK = threading.Lock()


def get_adapter(home: str) -> BrainAdapter:
    cfg = load_brain_config(home)
    kind = str(cfg.get("adapter") or "pi").strip() or "pi"
    key = (str(home), kind)
    with _ADAPTERS_LOCK:
        inst = _ADAPTERS.get(key)
        if inst is None:
            if kind == "claude-code":
                inst = ClaudeCodeAdapter(home=str(home))
            else:
                inst = PiBrainAdapter(home=str(home))
            _ADAPTERS[key] = inst
        return inst


_FIVE_TO_FOUR_RATING = {
    "BUY": "BUY",
    "OVERWEIGHT": "BUY",
    "HOLD": "HOLD",
    "UNDERWEIGHT": "SELL",
    "SELL": "SELL",
    "WATCH": "WATCH",
}


def publish_pi_report(home, payload: dict) -> dict:
    """将 Pi 单大脑分析报告一键落库到工作台正式研报（#research 可查看、可直接导出 PDF/MD）。"""
    if not isinstance(payload, dict):
        return {"ok": False, "error": {"code": "pi-brain/bad-args", "message": "请求体需为 JSON 对象"}}
    ticker = str(payload.get("ticker") or "").strip().upper()
    raw_rating = str(payload.get("rating") or "").strip().upper()
    report_md = str(payload.get("report") or payload.get("markdown") or "").strip()
    dossier_id = str(payload.get("dossier_id") or "").strip()
    sources = payload.get("sources") if isinstance(payload.get("sources"), list) else []

    if not raw_rating and report_md:
        extracted = extract_structured_decision(report_md)
        if extracted and extracted.get("rating"):
            raw_rating = str(extracted["rating"]).upper()
    mapped_rating = _FIVE_TO_FOUR_RATING.get(raw_rating)
    if not mapped_rating:
        return {
            "ok": False,
            "error": {"code": "pi-brain/bad-rating", "message": "rating 需为 Buy/Overweight/Hold/Underweight/Sell 或 BUY/HOLD/SELL/WATCH"},
        }

    if not sources and dossier_id:
        dos = v3_dossier.get_dossier(home, dossier_id)
        if dos.get("ok") and isinstance(dos.get("dossier"), dict):
            dobj = dos["dossier"]
            if not ticker and dobj.get("ticker"):
                ticker = str(dobj["ticker"]).upper()
            for dim_key, dim in (dobj.get("dimensions") or {}).items():
                if isinstance(dim, dict) and dim.get("ok") and dim.get("source"):
                    sources.append({
                        "name": str(dim.get("source")),
                        "as_of": str(dim.get("as_of") or dobj.get("as_of") or _utc_now()),
                        "reference": f"{dossier_id}:{dim_key} {dim.get('summary') or ''}".strip()[:160],
                    })

    if not ticker:
        return {"ok": False, "error": {"code": "pi-brain/bad-ticker", "message": "ticker 必填"}}
    if not report_md:
        return {"ok": False, "error": {"code": "pi-brain/empty-report", "message": "report 正文必填"}}

    try:
        saved = store_access.publish_research_report(
            home,
            ticker=ticker,
            rating=mapped_rating,
            report=report_md,
            sources=sources,
            session_id=str(payload.get("session_id") or "workbench"),
        )
    except store_access.WorkbenchError as error:
        return {"ok": False, "error": {"code": "pi-brain/publish-failed", "message": str(error)}}

    rid = saved["id"]
    return {
        "ok": True,
        "report": saved,
        "pdf_url": f"/api/v3/research/report.pdf?id={rid}",
        "research_url": "#/research",
        "source": "platform/store_access",
        "as_of": _utc_now(),
    }


def build_analysis_prompt(dossier: dict, *, question: str = "") -> str:
    """把 8 维确定性证据包组装为单大脑综合研判提示词（含强制 JSON 摘要块）。"""
    compact = {
        "dossier_id": dossier.get("dossier_id"),
        "ticker": dossier.get("ticker"),
        "market": dossier.get("market"),
        "depth": dossier.get("depth"),
        "as_of": dossier.get("as_of"),
        "coverage": dossier.get("coverage"),
        "conflict_matrix": dossier.get("conflict_matrix"),
        "dimensions": dossier.get("dimensions"),
    }
    user_note = f"\n用户补充问题：{question}\n" if str(question or "").strip() else ""
    return (
        "请基于以下刚刚实时采集的完整证据包（Evidence Dossier）完成综合分析。"
        "严禁编造缺失数据；下方 JSON 已包含本轮全部 8 维最新确定性数据与历史校准摘要，"
        "无需再重复调用 fetch_dossier 或 list_calibration，请直接产出结论。"
        f"{user_note}\n"
        "请按顺序输出：\n"
        "1. 结论摘要（五档评级：买入/增持/持有/减持/卖出，数据完整度、置信度不得超过 confidence_cap、参考价与失效条件价）；\n"
        "2. 八维事实与共振分析（引用具体数值、来源与 as_of）；\n"
        "3. 跨维度冲突解析与反向证伪清单（至少 2 条反向硬证据 + 明确失效条件 + 最坏情形评估）；\n"
        "4. 组合约束下的可执行观察/仓位建议与免责声明；\n"
        "5. 在文末附一段机器可读 JSON 代码块（```json ... ```），包含字段："
        '{"rating":"Buy|Overweight|Hold|Underweight|Sell","entry_price":number|null,'
        '"invalidation_price":number|null,"invalidation_rule":"string","thesis":"string","risks":["..."]}。\n\n'
        "证据包 JSON：\n```json\n"
        + json.dumps(compact, ensure_ascii=False, separators=(",", ":"))
        + "\n```"
    )


def extract_structured_decision(markdown_text: str) -> dict | None:
    """从单大脑回答末尾提取结构化 JSON 决策摘要（提不到返回 None，绝不正则硬猜）。"""
    if not isinstance(markdown_text, str) or not markdown_text.strip():
        return None
    blocks = re.findall(r"```json\s*(\{.*?\})\s*```", markdown_text, flags=re.S)
    for raw in reversed(blocks):
        try:
            obj = json.loads(raw)
        except ValueError:
            continue
        if isinstance(obj, dict) and obj.get("rating") in v3_calibration.VALID_RATINGS:
            return obj
    return None


def analyze_with_pi(v3_run, home, payload, *, adapter: BrainAdapter | None = None):
    """一体化单大脑综合分析：先确定性采集 8 维证据包，再由 Pi 单大脑综合研判。"""
    if not isinstance(payload, dict):
        return {"ok": False, "error": {"code": "pi-brain/bad-args", "message": "请求体需为 JSON 对象"}}
    ticker = str(payload.get("ticker") or "").strip()
    market = str(payload.get("market") or "").strip() or None
    cfg = load_brain_config(home)
    depth = str(payload.get("depth") or cfg.get("default_depth") or "full").strip().lower()
    question = str(payload.get("question") or "").strip()
    record_calibration = bool(payload.get("record_calibration", False))

    dossier = v3_dossier.build_dossier(v3_run, home, ticker=ticker, market=market, depth=depth, save=True)
    if not dossier.get("ok"):
        return dossier

    brain = adapter or get_adapter(home)
    st = brain.status(check_providers=True)
    if not st.get("brain_ready"):
        return {
            "ok": True,
            "mode": "dossier_only",
            "brain_ready": False,
            "brain_notice": (
                "已采集证据包与冲突矩阵；当前尚未登录任何 AI 订阅或配置 API Key，"
                "请先到工作台「接入与授权」页完成 Pi 登录（也可在决策大脑的渠道配置里操作），"
                "登录成功后即可启用综合研判。"
            ),
            "dossier": dossier,
            "analysis": None,
            "structured_decision": None,
            "calibration_record": None,
            "providers": st.get("providers") or [],
            "source": "platform/v3_dossier + pi_brain（未鉴权，仅返回确定性证据包）",
            "as_of": _utc_now(),
        }

    prompt = build_analysis_prompt(dossier, question=question)
    turn = brain.run_prompt(prompt)
    if not turn.get("ok"):
        return {
            "ok": True,
            "mode": "dossier_with_brain_error",
            "brain_ready": True,
            "dossier": dossier,
            "analysis": None,
            "brain_error": turn.get("error"),
            "structured_decision": None,
            "calibration_record": None,
            "source": "platform/v3_dossier + pi_brain",
            "as_of": _utc_now(),
        }

    answer = turn.get("answer") or ""
    structured = extract_structured_decision(answer)
    cal_rec = None
    if record_calibration and structured is not None:
        mkt_metrics = (((dossier.get("dimensions") or {}).get("market") or {}).get("data") or {}).get("metrics") or {}
        rec_res = v3_calibration.record_decision(home, {
            "dossier_id": dossier.get("dossier_id"),
            "ticker": dossier.get("ticker"),
            "market": dossier.get("market"),
            "rating": structured["rating"],
            "entry_price": structured.get("entry_price") or mkt_metrics.get("latest_close"),
            "invalidation_price": structured.get("invalidation_price"),
            "invalidation_rule": structured.get("invalidation_rule"),
            "thesis": structured.get("thesis") or "",
            "risks": structured.get("risks") or [],
            "coverage_score": dossier.get("coverage_score"),
            "as_of": dossier.get("as_of"),
        })
        if rec_res.get("ok"):
            cal_rec = rec_res.get("record")

    auto_trade = None
    if structured is not None and payload.get("auto_trade", True) is not False:
        try:
            auto_trade = paper_autotrade.process_brain_decision(
                home, dossier, structured, v3_run=v3_run
            )
        except Exception as auto_err:  # noqa: BLE001
            auto_trade = {"ok": False, "error": str(auto_err)[:200]}

    return {
        "ok": True,
        "mode": "full_synthesis",
        "brain_ready": True,
        "dossier": dossier,
        "analysis": {
            "markdown": answer,
            "tool_calls": turn.get("tool_calls") or [],
            "event_count": turn.get("event_count") or 0,
        },
        "structured_decision": structured,
        "calibration_record": cal_rec,
        "auto_trade": auto_trade,
        "source": "platform/v3_dossier + pi_brain",
        "as_of": _utc_now(),
    }


def register(app, v3_run, home):
    """注册 Pi 单大脑管理、全维综合分析与对话端点。"""

    @app.get("/api/v3/brain/pi/status")
    async def v3_brain_pi_status(check_providers: bool = True):
        adapter = get_adapter(home)
        result = await asyncio.to_thread(adapter.status, check_providers=check_providers)
        return JSONResponse(status_code=200, content=result)

    @app.get("/api/v3/brain/pi/models")
    async def v3_brain_pi_models():
        adapter = get_adapter(home)
        result = await asyncio.to_thread(adapter.list_models)
        return JSONResponse(status_code=200, content=result)

    @app.post("/api/v3/brain/pi/config")
    async def v3_brain_pi_config(request: Request):
        try:
            body = await request.json()
        except Exception as error:  # noqa: BLE001
            return JSONResponse(status_code=200, content={
                "ok": False, "error": {"code": "pi-brain/bad-json", "message": str(error)[:200]},
            })
        result = await asyncio.to_thread(save_brain_config, home, body)
        if result.get("ok"):
            # 重启常驻 RPC 进程以应用新模型/思考等级
            await asyncio.to_thread(get_adapter(home).stop)
        return JSONResponse(status_code=200, content=result)

    @app.post("/api/v3/brain/pi/analyze")
    async def v3_brain_pi_analyze(request: Request):
        try:
            body = await request.json()
        except Exception as error:  # noqa: BLE001
            return JSONResponse(status_code=200, content={
                "ok": False, "error": {"code": "pi-brain/bad-json", "message": str(error)[:200]},
            })
        result = await asyncio.to_thread(analyze_with_pi, v3_run, home, body)
        return JSONResponse(status_code=200, content=result)

    @app.post("/api/v3/brain/pi/chat")
    async def v3_brain_pi_chat(request: Request):
        try:
            body = await request.json()
        except Exception as error:  # noqa: BLE001
            return JSONResponse(status_code=200, content={
                "ok": False, "error": {"code": "pi-brain/bad-json", "message": str(error)[:200]},
            })
        if not isinstance(body, dict):
            return JSONResponse(status_code=200, content={
                "ok": False, "error": {"code": "pi-brain/bad-args", "message": "请求体需为 JSON 对象"},
            })

        adapter = get_adapter(home)
        if body.get("action") == "abort":
            res = await asyncio.to_thread(adapter.abort)
            return JSONResponse(status_code=200, content=res)

        message = str(body.get("message") or "").strip()
        if not message:
            return JSONResponse(status_code=200, content={
                "ok": False, "error": {"code": "pi-brain/empty-message", "message": "message 必填"},
            })

        attached_dossier = None
        ticker = str(body.get("ticker") or "").strip()
        if ticker:
            depth = str(body.get("depth") or "quick").strip().lower()
            attached_dossier = await asyncio.to_thread(
                v3_dossier.build_dossier, v3_run, home, ticker=ticker, depth=depth, save=True,
            )
            if attached_dossier.get("ok"):
                message = build_analysis_prompt(attached_dossier, question=message)

        behavior = body.get("streaming_behavior")
        if body.get("stream"):
            async def event_stream():
                loop = asyncio.get_running_loop()
                queue: asyncio.Queue = asyncio.Queue()
                sentinel = object()

                def worker():
                    try:
                        for ev in adapter.stream_prompt(message, streaming_behavior=behavior):
                            loop.call_soon_threadsafe(queue.put_nowait, ev)
                    except Exception as error:  # noqa: BLE001
                        loop.call_soon_threadsafe(
                            queue.put_nowait,
                            {"type": "result", "ok": False, "error": {"code": "pi-brain/stream-failed", "message": str(error)[:240]}},
                        )
                    finally:
                        loop.call_soon_threadsafe(queue.put_nowait, sentinel)

                threading.Thread(target=worker, name="pi-sse-worker", daemon=True).start()
                yield f"data: {json.dumps({'type': 'start', 'dossier_id': (attached_dossier or {}).get('dossier_id')}, ensure_ascii=False)}\n\n"
                while True:
                    item = await queue.get()
                    if item is sentinel:
                        break
                    yield f"data: {json.dumps(item, ensure_ascii=False)}\n\n"

            return StreamingResponse(
                event_stream(),
                media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
            )

        turn = await asyncio.to_thread(adapter.run_prompt, message, streaming_behavior=behavior)
        return JSONResponse(status_code=200, content={
            **turn,
            "dossier": attached_dossier,
            "source": "platform/pi_brain",
            "as_of": _utc_now(),
        })

    @app.post("/api/v3/brain/pi/publish")
    async def v3_brain_pi_publish(request: Request):
        try:
            body = await request.json()
        except Exception as error:  # noqa: BLE001
            return JSONResponse(status_code=200, content={
                "ok": False, "error": {"code": "pi-brain/bad-json", "message": str(error)[:200]},
            })
        result = await asyncio.to_thread(publish_pi_report, home, body)
        return JSONResponse(status_code=200, content=result)

    async def _pi_auth_body(request: Request):
        try:
            body = await request.json()
        except Exception as error:  # noqa: BLE001
            return None, JSONResponse(status_code=200, content={
                "ok": False, "error": {"code": "pi-auth/bad-json", "message": str(error)[:200]},
            })
        if not isinstance(body, dict):
            return None, JSONResponse(status_code=200, content={
                "ok": False, "error": {"code": "pi-auth/bad-json", "message": "请求体必须是 JSON 对象"},
            })
        return body, None

    @app.get("/api/v3/brain/pi/auth")
    async def v3_brain_pi_auth(check_providers: bool = True):
        from server.pi_auth import get_manager
        result = await asyncio.to_thread(get_manager(home).status, check_providers=check_providers)
        return JSONResponse(status_code=200, content=result)

    @app.post("/api/v3/brain/pi/auth/login")
    async def v3_brain_pi_auth_login(request: Request):
        from server.pi_auth import get_manager
        body, error = await _pi_auth_body(request)
        if error is not None:
            return error
        result = await asyncio.to_thread(
            get_manager(home).start_login, body.get("provider"), body.get("method"))
        return JSONResponse(status_code=200, content=result)

    @app.post("/api/v3/brain/pi/auth/submit")
    async def v3_brain_pi_auth_submit(request: Request):
        from server.pi_auth import get_manager
        body, error = await _pi_auth_body(request)
        if error is not None:
            return error
        # 提交值只写入伪终端，响应里绝不回显。
        result = await asyncio.to_thread(get_manager(home).submit, body.get("value"))
        return JSONResponse(status_code=200, content=result)

    @app.post("/api/v3/brain/pi/auth/cancel")
    async def v3_brain_pi_auth_cancel():
        from server.pi_auth import get_manager
        result = await asyncio.to_thread(get_manager(home).cancel)
        return JSONResponse(status_code=200, content=result)

    @app.post("/api/v3/brain/pi/auth/logout")
    async def v3_brain_pi_auth_logout(request: Request):
        from server.pi_auth import get_manager
        body, error = await _pi_auth_body(request)
        if error is not None:
            return error
        result = await asyncio.to_thread(get_manager(home).logout, body.get("provider"))
        return JSONResponse(status_code=200, content=result)
