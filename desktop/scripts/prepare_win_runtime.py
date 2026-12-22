#!/usr/bin/env python3
"""组装 Windows 桌面包内嵌运行时：CPython embeddable + 依赖 + Node + Pi。

产物目录：desktop/win-runtime/{python,node,pi}
不下载、不复制任何密钥、token、.env、auth.json。
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import urllib.request
import zipfile
from pathlib import Path

DESKTOP = Path(__file__).resolve().parents[1]
RUNTIME = DESKTOP / "win-runtime"
CACHE = DESKTOP / ".runtime-cache"
REQ = DESKTOP / "runtime-requirements.txt"
PYTHON_VERSION = "3.14.8"
NODE_VERSION = "24.12.0"
PI_PACKAGE = "@earendil-works/pi-coding-agent@1.10.0"
PYTHON_URL = f"https://www.python.org/ftp/python/{PYTHON_VERSION}/python-{PYTHON_VERSION}-embed-amd64.zip"
NODE_URL = f"https://nodejs.org/dist/v{NODE_VERSION}/node-v{NODE_VERSION}-win-x64.zip"
SECRET_NAMES = {".env", "auth.json", "credentials.json"}
SECRET_SUFFIXES = {".key", ".p12", ".pfx"}


def download(url: str, dest: Path) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists() and dest.stat().st_size > 0:
        print(f"cache hit {dest.name}")
        return dest
    print(f"download {url}")
    urllib.request.urlretrieve(url, dest)
    return dest


def unzip(archive: Path, dest: Path) -> None:
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    with zipfile.ZipFile(archive) as zf:
        zf.extractall(dest)


def enable_site_packages(python_dir: Path) -> None:
    pth = next(python_dir.glob("python*._pth"))
    text = pth.read_text(encoding="utf-8")
    lines = [line.rstrip("\r") for line in text.splitlines()]
    if "Lib\\site-packages" not in lines and "Lib/site-packages" not in lines:
        lines.append("Lib\\site-packages")
    if "import site" not in lines:
        lines = [("import site" if line.strip() == "#import site" else line) for line in lines]
        if "import site" not in lines:
            lines.append("import site")
    pth.write_text("\n".join(lines) + "\n", encoding="utf-8")
    (python_dir / "Lib" / "site-packages").mkdir(parents=True, exist_ok=True)


def extract_wheel(wheel: Path, target: Path) -> None:
    with zipfile.ZipFile(wheel) as zf:
        for info in zf.infolist():
            name = info.filename
            if name.endswith("/"):
                continue
            dest_rel = name
            if ".data/" in name:
                parts = name.split(".data/", 1)[1].split("/", 1)
                if len(parts) != 2:
                    continue
                kind, rest = parts
                if kind in {"purelib", "platlib"}:
                    dest_rel = rest
                elif kind in {"scripts", "data", "headers"}:
                    dest_rel = str(Path("..") / kind / rest)
                else:
                    continue
            dest = (target / dest_rel).resolve()
            dest.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(info) as src, open(dest, "wb") as out:
                shutil.copyfileobj(src, out)


def install_wheels(python_dir: Path) -> None:
    wheels = CACHE / "wheels"
    if wheels.exists():
        shutil.rmtree(wheels)
    wheels.mkdir(parents=True)
    cmd = [
        sys.executable, "-m", "pip", "download",
        "-r", str(REQ),
        "-d", str(wheels),
        "--platform", "win_amd64",
        "--python-version", "314",
        "--implementation", "cp",
        "--only-binary=:all:",
    ]
    print(" ".join(cmd))
    subprocess.check_call(cmd)
    target = python_dir / "Lib" / "site-packages"
    target.mkdir(parents=True, exist_ok=True)
    for wheel in sorted(wheels.glob("*.whl")):
        print(f"extract {wheel.name}")
        extract_wheel(wheel, target)


def install_pi(runtime: Path) -> None:
    pi_dir = runtime / "pi"
    if pi_dir.exists():
        shutil.rmtree(pi_dir)
    pi_dir.mkdir(parents=True)
    (pi_dir / "package.json").write_text(
        '{\n  "name": "dsh-bundled-pi",\n  "private": true,\n  "version": "1.0.1"\n}\n',
        encoding="utf-8",
    )
    env = os.environ.copy()
    env["npm_config_os"] = "win32"
    env["npm_config_cpu"] = "x64"
    env["npm_config_prefix"] = str(pi_dir)
    env.pop("npm_config_platform", None)
    env.pop("npm_config_arch", None)
    subprocess.check_call(
        [
            "npm", "install",
            "--prefix", str(pi_dir),
            "--omit=dev", "--no-fund", "--no-audit",
            PI_PACKAGE,
        ],
        cwd=pi_dir,
        env=env,
    )
    leaked = DESKTOP / "node_modules" / "@earendil-works"
    if leaked.exists():
        shutil.rmtree(leaked)
    (pi_dir / "pi.cmd").write_text(
        "@echo off\r\n"
        "\"%~dp0..\\node\\node.exe\" \"%~dp0node_modules\\@earendil-works\\pi-coding-agent\\dist\\bundle\\cli.js\" %*\r\n",
        encoding="utf-8",
    )


def build_pi_exe(runtime: Path) -> None:
    src = DESKTOP / "scripts" / "pi_launcher.c"
    out = runtime / "pi" / "pi.exe"
    compiler = shutil.which("x86_64-w64-mingw32-gcc")
    if not compiler:
        raise SystemExit("缺少 x86_64-w64-mingw32-gcc，无法生成 Windows pi.exe")
    subprocess.check_call([compiler, "-O2", "-s", "-o", str(out), str(src)])


def assert_no_secrets(root: Path) -> None:
    bad = []
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        name = path.name.lower()
        if name in SECRET_NAMES or name.startswith(".env.") or path.suffix.lower() in SECRET_SUFFIXES:
            bad.append(str(path.relative_to(root)))
            continue
        if path.suffix.lower() == ".pem":
            try:
                text = path.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            if "PRIVATE KEY" in text:
                bad.append(str(path.relative_to(root)))
    if bad:
        raise SystemExit("运行时目录含密钥文件，已中止：\n" + "\n".join(bad[:20]))


def main() -> int:
    CACHE.mkdir(parents=True, exist_ok=True)
    RUNTIME.mkdir(parents=True, exist_ok=True)

    py_zip = download(PYTHON_URL, CACHE / f"python-{PYTHON_VERSION}-embed-amd64.zip")
    node_zip = download(NODE_URL, CACHE / f"node-v{NODE_VERSION}-win-x64.zip")

    python_dir = RUNTIME / "python"
    unzip(py_zip, python_dir)
    enable_site_packages(python_dir)
    install_wheels(python_dir)

    node_extract = CACHE / "node-extract"
    unzip(node_zip, node_extract)
    nested = next(node_extract.glob("node-v*-win-x64"))
    node_dir = RUNTIME / "node"
    if node_dir.exists():
        shutil.rmtree(node_dir)
    shutil.copytree(nested, node_dir)

    install_pi(RUNTIME)
    build_pi_exe(RUNTIME)
    assert_no_secrets(RUNTIME)

    required = [
        python_dir / "python.exe",
        python_dir / "Lib" / "site-packages" / "fastapi",
        node_dir / "node.exe",
        RUNTIME / "pi" / "pi.exe",
        RUNTIME / "pi" / "node_modules" / "@earendil-works" / "pi-coding-agent" / "dist" / "bundle" / "cli.js",
    ]
    missing = [str(p) for p in required if not p.exists()]
    if missing:
        raise SystemExit("运行时不完整：\n" + "\n".join(missing))
    print(f"win runtime ready: {RUNTIME}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
