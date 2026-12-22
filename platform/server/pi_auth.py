"""Pi 登录授权会话：页面发起 ``pi auth login/logout``，密钥与 token 永不回显。

``pi auth login`` 要求交互终端。本模块用伪终端拉起登录进程，解析授权 URL、设备码与
后续提示，供设置页展示可点击入口；用户粘贴回调地址、授权码或 API Key 后写回伪终端。
响应只给阶段、提示与链接，不包含提交值、密钥或 token。
"""
from __future__ import annotations

import os
import pty
import re
import select
import shutil
import signal
import threading
import time
from typing import Callable

from server.pi_brain import PROVIDER_CATALOG, _resolve_pi_agent_dir, get_adapter, load_brain_config

PROVIDER_IDS = frozenset(item["id"] for item in PROVIDER_CATALOG)
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b].*?(?:\x07|\x1b\\)|\x1b.")
URL_RE = re.compile(r"https?://[^\s]+")
DEVICE_RE = re.compile(
    r"Open\s+(https?://\S+)\s+and enter code:\s*([A-Za-z0-9-]+)", re.I)
PROMPT_RE = re.compile(r"(.+[:：]\s*(?:\([^)]*\)\s*)?:?\s*)$")
SUCCESS_MARKERS = ("Credentials saved", "Logged in to", "Saved API key")
FAIL_MARKERS = ("Failed to log in", "Login cancelled", "requires an interactive terminal",
                "Unknown provider")
SESSION_TTL_SECONDS = 600


def _clean(text: str) -> str:
    return ANSI_RE.sub("", text or "").replace("\r", "")


def _redact(text: str) -> str:
    """去掉可能夹带的密钥形态片段，避免提示原文把秘密带回页面。"""
    cleaned = _clean(text)
    cleaned = re.sub(r"(?i)(api[_-]?key|token|secret|password)\s*[:=]\s*\S+", r"\1=<redacted>", cleaned)
    cleaned = re.sub(r"\b(sk-|xai-|ghp_|gho_)[A-Za-z0-9_\-]{8,}\b", "<redacted>", cleaned)
    return cleaned


class PiAuthSession:
    """单次登录会话：一个伪终端进程 + 解析后的公开状态。"""

    def __init__(self, *, provider: str, method: str, pi_bin: str, home: str = "", spawn=None):
        self.provider = provider
        self.method = method
        self.pi_bin = pi_bin
        self.home = str(home or "")
        self._spawn = spawn
        self.phase = "starting"
        self.auth_url = None
        self.user_code = None
        self.prompt = None
        self.prompt_secret = False
        self.message = "正在发起登录…"
        self.error = None
        self.started_at = time.time()
        self._pid = None
        self._fd = None
        self._buf = ""
        self._lock = threading.Lock()
        self._reader = None
        self._closed = False

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "provider": self.provider,
                "method": self.method,
                "phase": self.phase,
                "auth_url": self.auth_url,
                "user_code": self.user_code,
                "prompt": self.prompt,
                "prompt_secret": self.prompt_secret,
                "message": self.message,
                "error": self.error,
                "started_at": self.started_at,
            }

    def start(self) -> dict:
        argv = [self.pi_bin, "auth", "login", self.provider]
        if self.method == "api_key":
            argv.append("--api-key")
        else:
            argv.append("--no-browser")
        if self._spawn is not None:
            self._spawn(self, argv)
            return self.snapshot()
        pid, fd = pty.fork()
        if pid == 0:
            os.environ.setdefault("TERM", "dumb")
            cfg = load_brain_config(getattr(self, "home", "") or "")
            os.environ["PI_CODING_AGENT_DIR"] = str(_resolve_pi_agent_dir(cfg))
            os.execvp(argv[0], argv)
        self._pid = pid
        self._fd = fd
        self._reader = threading.Thread(target=self._read_loop, name="pi-auth-login", daemon=True)
        self._reader.start()
        return self.snapshot()

    def submit(self, value: str) -> dict:
        text = "" if value is None else str(value)
        with self._lock:
            if self.phase not in ("waiting_input", "waiting_browser"):
                return {"ok": False, "error": {"code": "pi-auth/not-waiting",
                                               "message": "当前没有等待输入的登录步骤"}}
            fd = self._fd
            self.prompt = None
            self.phase = "running"
            self.message = "已提交，等待 Pi 继续登录…"
        if self._spawn is not None and fd is None:
            return {"ok": True, "session": self.snapshot()}
        if fd is None:
            return {"ok": False, "error": {"code": "pi-auth/no-session", "message": "登录进程已结束"}}
        os.write(fd, (text + "\n").encode("utf-8"))
        return {"ok": True, "session": self.snapshot()}

    def cancel(self) -> dict:
        with self._lock:
            if self.phase != "success":
                self.phase = "cancelled"
                self.message = "已取消登录"
                self.prompt = None
                self.error = None
        self._stop_process()
        return {"ok": True, "session": self.snapshot()}

    def _read_loop(self):
        fd = self._fd
        deadline = self.started_at + SESSION_TTL_SECONDS
        while not self._closed and time.time() < deadline:
            try:
                ready, _, _ = select.select([fd], [], [], 0.3)
            except (OSError, ValueError):
                break
            if fd not in ready:
                if self._pid and os.waitpid(self._pid, os.WNOHANG)[0]:
                    break
                continue
            try:
                chunk = os.read(fd, 4096)
            except OSError:
                break
            if not chunk:
                break
            self._ingest(chunk.decode("utf-8", "replace"))
        self._finish_from_process()

    def _ingest(self, chunk: str):
        with self._lock:
            if self.phase == "cancelled" or self._closed:
                return
            self._buf += chunk
            text = _clean(self._buf)
            url_match = URL_RE.search(text)
            if url_match and not self.auth_url:
                self.auth_url = url_match.group(0).rstrip(").,]")
            device = DEVICE_RE.search(text)
            if device:
                self.auth_url = device.group(1).rstrip(").,]")
                self.user_code = device.group(2)
            if any(marker in text for marker in SUCCESS_MARKERS):
                self.phase = "success"
                self.message = "登录成功，凭据已保存。页面不会显示密钥或 token。"
                self.prompt = None
                return
            if any(marker in text for marker in FAIL_MARKERS):
                self.phase = "error"
                self.error = _redact(text.strip().splitlines()[-1] if text.strip() else "登录失败")
                self.message = self.error
                self.prompt = None
                return
            last = text.rstrip()
            prompt_line = last.splitlines()[-1] if last else ""
            if prompt_line.endswith(":") or prompt_line.endswith(": ") or "paste the final redirect" in prompt_line.lower() or prompt_line.endswith("here:"):
                self.prompt = _redact(prompt_line.strip())
                self.prompt_secret = "api key" in prompt_line.lower() or "token" in prompt_line.lower()
                self.phase = "waiting_input"
                self.message = "请按提示完成授权或输入。"
            elif self.auth_url or self.user_code or "Waiting for authentication" in text:
                self.phase = "waiting_browser"
                self.message = "请打开授权链接，在浏览器完成登录。完成后本页会自动刷新状态。"

    def _finish_from_process(self):
        code = None
        if self._pid:
            try:
                waited = os.waitpid(self._pid, os.WNOHANG)
                if waited[0] == 0:
                    try:
                        os.kill(self._pid, signal.SIGTERM)
                    except OSError:
                        pass
                    waited = os.waitpid(self._pid, 0)
                code = os.waitstatus_to_exitcode(waited[1]) if waited[0] else None
            except (ChildProcessError, OSError):
                code = None
        with self._lock:
            if self.phase == "success":
                return
            if self.phase == "cancelled" or self._closed:
                self.phase = "cancelled"
                self.message = "已取消登录"
                self.prompt = None
                self.error = None
                self._close_fd()
                return
            text = _clean(self._buf)
            if any(marker in text for marker in SUCCESS_MARKERS) or code == 0:
                self.phase = "success"
                self.message = "登录成功，凭据已保存。页面不会显示密钥或 token。"
                self.prompt = None
            elif self.phase not in ("error",):
                self.phase = "error"
                self.error = _redact((text.strip().splitlines() or ["登录未完成"])[-1])[:240]
                self.message = self.error
                self.prompt = None
        self._close_fd()

    def _stop_process(self):
        self._closed = True
        pid = self._pid
        if pid:
            for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGKILL):
                try:
                    os.kill(pid, sig)
                except OSError:
                    break
                time.sleep(0.05)
                try:
                    waited = os.waitpid(pid, os.WNOHANG)
                    if waited[0]:
                        break
                except (ChildProcessError, OSError):
                    break
        self._close_fd()

    def _close_fd(self):
        fd = self._fd
        self._fd = None
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


class PiAuthManager:
    def __init__(self, home: str, *, spawn: Callable | None = None, runner=None):
        self.home = str(home)
        self._spawn = spawn
        self._runner = runner
        self._lock = threading.Lock()
        self._session: PiAuthSession | None = None

    def resolve_bin(self) -> str | None:
        cfg = load_brain_config(self.home)
        custom = cfg.get("pi_bin") or os.environ.get("QUANT_PI_BIN") or ""
        if custom:
            return shutil.which(custom) or (custom if os.path.isfile(custom) else None)
        return shutil.which("pi")

    def status(self, *, check_providers: bool = True) -> dict:
        adapter = get_adapter(self.home)
        providers = adapter.check_providers() if check_providers else []
        session = None
        with self._lock:
            if self._session is not None:
                session = self._session.snapshot()
                if session["phase"] == "success":
                    adapter.stop()
        ready = [row["id"] for row in providers if row.get("ready")]
        return {
            "ok": True,
            "installed": bool(self.resolve_bin()),
            "providers": providers,
            "ready_providers": ready,
            "session": session,
            "note": "只返回登录状态与授权入口，不回显密钥或 token。",
            "source": "platform/pi_auth",
        }

    def start_login(self, provider: str, method: str | None = None) -> dict:
        provider = str(provider or "").strip()
        if provider not in PROVIDER_IDS:
            return {"ok": False, "error": {"code": "pi-auth/unknown-provider",
                                           "message": f"不支持的渠道 {provider!r}"}}
        meta = next(item for item in PROVIDER_CATALOG if item["id"] == provider)
        chosen = str(method or "").strip() or (
            "api_key" if meta["auth_type"] == "api_key" else "oauth")
        if chosen not in ("oauth", "api_key"):
            return {"ok": False, "error": {"code": "pi-auth/bad-method",
                                           "message": "method 只能是 oauth 或 api_key"}}
        pi_bin = self.resolve_bin()
        if not pi_bin:
            return {"ok": False, "error": {"code": "pi-brain/not-installed",
                                           "message": "未找到 pi 命令"}}
        with self._lock:
            if self._session is not None and self._session.phase in (
                    "starting", "running", "waiting_input", "waiting_browser"):
                self._session.cancel()
            session = PiAuthSession(
                provider=provider, method=chosen, pi_bin=pi_bin, home=self.home, spawn=self._spawn)
            self._session = session
        session.start()
        # 给伪终端一点时间吐出首屏提示/授权链接
        deadline = time.time() + 4.0
        while time.time() < deadline:
            snap = session.snapshot()
            if snap["phase"] in ("waiting_input", "waiting_browser", "success", "error"):
                break
            time.sleep(0.1)
        return {"ok": True, "session": session.snapshot()}

    def submit(self, value: str) -> dict:
        with self._lock:
            session = self._session
        if session is None:
            return {"ok": False, "error": {"code": "pi-auth/no-session", "message": "当前没有进行中的登录"}}
        result = session.submit(value)
        if result.get("ok"):
            if session._spawn is None:
                deadline = time.time() + 3.0
                while time.time() < deadline:
                    snap = session.snapshot()
                    if snap["phase"] in ("waiting_input", "waiting_browser", "success", "error"):
                        break
                    time.sleep(0.1)
            if session.snapshot()["phase"] == "success":
                get_adapter(self.home).stop()
            result["session"] = session.snapshot()
        return result

    def cancel(self) -> dict:
        with self._lock:
            session = self._session
        if session is None:
            return {"ok": True, "session": None}
        return session.cancel()

    def logout(self, provider: str) -> dict:
        provider = str(provider or "").strip()
        if provider not in PROVIDER_IDS:
            return {"ok": False, "error": {"code": "pi-auth/unknown-provider",
                                           "message": f"不支持的渠道 {provider!r}"}}
        pi_bin = self.resolve_bin()
        if not pi_bin:
            return {"ok": False, "error": {"code": "pi-brain/not-installed",
                                           "message": "未找到 pi 命令"}}
        if self._runner is not None:
            code, stdout, stderr = self._runner([pi_bin, "auth", "logout", provider], 8.0)
        else:
            import subprocess
            try:
                proc = subprocess.run(
                    [pi_bin, "auth", "logout", provider],
                    capture_output=True, text=True, timeout=8.0, check=False)
                code, stdout, stderr = proc.returncode, proc.stdout or "", proc.stderr or ""
            except (OSError, subprocess.TimeoutExpired) as error:
                return {"ok": False, "error": {"code": "pi-auth/logout-failed",
                                               "message": str(error)[:200]}}
        get_adapter(self.home).stop()
        text = _redact((stdout or stderr or "").strip())
        if code != 0:
            return {"ok": False, "error": {"code": "pi-auth/logout-failed",
                                           "message": text[:200] or "退出登录失败"}}
        with self._lock:
            if self._session is not None and self._session.provider == provider:
                self._session = None
        return {"ok": True, "provider": provider, "message": text or "已退出登录",
                "status": self.status()}


_MANAGERS: dict[str, PiAuthManager] = {}
_MANAGERS_LOCK = threading.Lock()


def get_manager(home: str) -> PiAuthManager:
    key = str(home)
    with _MANAGERS_LOCK:
        inst = _MANAGERS.get(key)
        if inst is None:
            inst = PiAuthManager(key)
            _MANAGERS[key] = inst
        return inst
