"""
一键打包无黑框原生桌面软件 CrossBorderHarness.exe（双击直开登录界面，无需 .bat）。
"""

import os
import shutil
import subprocess
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))


def main() -> None:
    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--windowed",
        "--name",
        "CrossBorderHarness",
        "--add-data",
        f"{os.path.join(ROOT, 'harness_core', 'static')};harness_core/static",
        "--hidden-import",
        "plugins.amazon_review.plugin",
        "--hidden-import",
        "plugins.amazon_review.tools",
        "--hidden-import",
        "plugins.amazon_review.fallback_scheduler",
        "--hidden-import",
        "plugins.ops_bi.plugin",
        "--hidden-import",
        "plugins.ops_bi.tools",
        "--hidden-import",
        "plugins.mail_support.plugin",
        "--hidden-import",
        "plugins.mail_support.tools",
        os.path.join(ROOT, "desktop_app.py"),
    ]
    print("正在打包原生桌面端 EXE（无黑框模式）...")
    subprocess.run(cmd, check=True, cwd=ROOT)

    dist_app = os.path.join(ROOT, "dist", "CrossBorderHarness")
    # 复制可插拔插件目录与脱敏演示数据（严禁复制 .env 密钥及浏览器会话缓存 webview_profile）
    for folder in ("plugins", "data"):
        src = os.path.join(ROOT, folder)
        dst = os.path.join(dist_app, folder)
        if os.path.exists(dst):
            shutil.rmtree(dst)
        shutil.copytree(
            src,
            dst,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "webview_profile", ".dsh_last_url", ".env"),
        )
    os.makedirs(os.path.join(dist_app, "exports"), exist_ok=True)
    os.makedirs(os.path.join(dist_app, "workspace_files"), exist_ok=True)
    shutil.copy2(os.path.join(ROOT, ".env.example"), os.path.join(dist_app, ".env.example"))

    print(f"\n打包完成！直接双击运行：{os.path.join(dist_app, 'CrossBorderHarness.exe')}")


if __name__ == "__main__":
    main()
