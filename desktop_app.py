"""
跨境 AI Harness 独立本地桌面软件入口（无黑框、无 .bat、原生 Windows 桌面窗口）。

运行方式：
- 开发直接启动：.venv\\Scripts\\python.exe desktop_app.py
- 打包独立 EXE：.venv\\Scripts\\python.exe build_desktop_exe.py
  双击 dist\\CrossBorderHarness\\CrossBorderHarness.exe 即可像普通桌面软件一样打开登录界面。
"""

from __future__ import annotations

import os
import socket
import sys
import threading
import time
import urllib.request

import uvicorn
import webview

from harness_core.server import create_harness_app


def _pick_free_port(preferred: int = 8015) -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        if s.connect_ex(("127.0.0.1", preferred)) != 0:
            return preferred
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _wait_server_ready(url: str, timeout_sec: float = 15.0) -> bool:
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1.0) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            time.sleep(0.15)
    return False


def main() -> None:
    if getattr(sys, "frozen", False):
        runtime_root = os.path.dirname(sys.executable)
    else:
        runtime_root = os.path.dirname(os.path.abspath(__file__))

    port = _pick_free_port(8015)
    app = create_harness_app(
        harness_db_path=os.path.join(runtime_root, "data", "harness_platform.db"),
        plugins_dir=os.path.join(runtime_root, "plugins"),
        sandbox_root=runtime_root,
        plugin_context={
            "amazon_db_path": os.path.join(runtime_root, "data", "amazon_reviews.db"),
            "export_dir": os.path.join(runtime_root, "exports"),
        },
    )

    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    t = threading.Thread(target=server.run, daemon=True)
    t.start()

    base_url = f"http://127.0.0.1:{port}"
    _wait_server_ready(f"{base_url}/api/health", timeout_sec=15.0)

    webview.create_window(
        title="跨境 AI Harness 桌面工作台 v3.0",
        url=base_url,
        width=1340,
        height=850,
        min_size=(1040, 680),
        background_color="#0f172a",
    )
    webview.start()
    server.should_exit = True


if __name__ == "__main__":
    main()
