#!/usr/bin/env python3
"""组装 macOS 桌面包内嵌运行时：relocatable CPython + 依赖 + Node + Pi。

产物目录：desktop/mac-runtime/{python,node,pi}
不下载、不复制任何密钥、token、.env、auth.json。
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tarfile
import urllib.request
from pathlib import Path

DESKTOP = Path(__file__).resolve().parents[1]
RUNTIME = DESKTOP / "mac-runtime"
CACHE = DESKTOP / ".runtime-cache"
REQ = DESKTOP / "runtime-requirements.txt"
PYTHON_RELEASE = "20261215"
PYTHON_VERSION = "3.14.11"
NODE_VERSION = "24.12.0"
PI_PACKAGE = "@earendil-works/pi-coding-agent@1.10.0"
PYTHON_URL = (
    "https://github.com/astral-sh/python-build-standalone/releases/download/"
    f"{PYTHON_RELEASE}/cpython-{PYTHON_VERSION}%2B{PYTHON_RELEASE}-aarch64-apple-darwin-install_only_stripped.tar.gz"
)
NODE_URL = f"https://nodejs.org/dist/v{NODE_VERSION}/node-v{NODE_VERSION}-darwin-arm64.tar.gz"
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


def extract_tar(archive: Path, dest: Path) -> None:
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    with tarfile.open(archive, "r:gz") as tf:
        tf.extractall(dest, filter="data")


def install_python(runtime: Path) -> Path:
    archive = download(
        PYTHON_URL,
        CACHE / f"cpython-{PYTHON_VERSION}-{PYTHON_RELEASE}-aarch64-apple-darwin-install_only_stripped.tar.gz",
    )
    extract_root = CACHE / "python-mac-extract"
    extract_tar(archive, extract_root)
    nested = extract_root / "python"
    if not nested.is_dir():
        raise SystemExit("Python standalone 解压后缺少 python/ 目录")
    python_dir = runtime / "python"
    if python_dir.exists():
        shutil.rmtree(python_dir)
    shutil.copytree(nested, python_dir, symlinks=True)
    py = python_dir / "bin" / "python3"
    subprocess.check_call([str(py), "-m", "ensurepip", "--upgrade"])
    subprocess.check_call([str(py), "-m", "pip", "install", "--upgrade", "pip"])
    subprocess.check_call([str(py), "-m", "pip", "install", "-r", str(REQ)])
    return python_dir


def install_node(runtime: Path) -> Path:
    archive = download(NODE_URL, CACHE / f"node-v{NODE_VERSION}-darwin-arm64.tar.gz")
    extract_root = CACHE / "node-mac-extract"
    extract_tar(archive, extract_root)
    nested = next(extract_root.glob("node-v*-darwin-arm64"))
    node_dir = runtime / "node"
    if node_dir.exists():
        shutil.rmtree(node_dir)
    shutil.copytree(nested, node_dir, symlinks=True)
    return node_dir


def install_pi(runtime: Path) -> None:
    pi_dir = runtime / "pi"
    if pi_dir.exists():
        shutil.rmtree(pi_dir)
    pi_dir.mkdir(parents=True)
    (pi_dir / "package.json").write_text(
        '{\n  "name": "dsh-bundled-pi",\n  "private": true,\n  "version": "1.0.2"\n}\n',
        encoding="utf-8",
    )
    env = os.environ.copy()
    env["npm_config_prefix"] = str(pi_dir)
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
    launcher = pi_dir / "pi"
    launcher.write_text(
        "#!/bin/bash\n"
        'DIR="$(cd "$(dirname "$0")" && pwd)"\n'
        'exec "$DIR/../node/bin/node" "$DIR/node_modules/@earendil-works/pi-coding-agent/dist/bundle/cli.js" "$@"\n',
        encoding="utf-8",
    )
    launcher.chmod(0o755)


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
    if sys.platform != "darwin":
        raise SystemExit("prepare_mac_runtime.py 只能在 macOS 上运行")
    CACHE.mkdir(parents=True, exist_ok=True)
    RUNTIME.mkdir(parents=True, exist_ok=True)

    python_dir = install_python(RUNTIME)
    node_dir = install_node(RUNTIME)
    install_pi(RUNTIME)
    assert_no_secrets(RUNTIME)

    required = [
        python_dir / "bin" / "python3",
        python_dir / "lib" / "python3.14" / "site-packages" / "fastapi",
        node_dir / "bin" / "node",
        RUNTIME / "pi" / "pi",
        RUNTIME / "pi" / "node_modules" / "@earendil-works" / "pi-coding-agent" / "dist" / "bundle" / "cli.js",
    ]
    missing = [str(p) for p in required if not p.exists()]
    if missing:
        raise SystemExit("运行时不完整：\n" + "\n".join(missing))
    print(f"mac runtime ready: {RUNTIME}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
