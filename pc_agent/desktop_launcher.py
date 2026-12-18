"""Electron 桌面端启动器：定位前端资源 / 拉起 Electron 并连接本地 API 后端。"""
from __future__ import annotations

import logging
import os
import subprocess
import sys
from pathlib import Path

_UI_DIR = Path(__file__).resolve().parent.parent / "ui"



def _electron_command() -> list[str] | None:
    """定位 Electron 启动命令（支持 Electron 45 的按需下载布局）。"""
    exe = "electron.exe" if sys.platform == "win32" else "electron"
    dist_exe = _UI_DIR / "node_modules" / "electron" / "dist" / exe
    if dist_exe.is_file():
        return [str(dist_exe)]
    cli = _UI_DIR / "node_modules" / "electron" / "cli.js"
    if cli.is_file():
        import shutil
        node = shutil.which("node") or "node"
        return [node, str(cli)]
    return None


def _has_ui_build() -> bool:
    return (_UI_DIR / "dist" / "index.html").is_file()


HAS_GUI = _electron_command() is not None


def run_gui(controller, logger: logging.Logger = None) -> int:
    """启动本地 API 后端并用 Electron 打开桌面界面（阻塞到窗口退出）。

    ``python pc_agent/main.py`` 的默认路径：Python 侧已经启动了监控线程，
    只需起 HTTP 后端并通过 ``GUARDIAN_API_URL`` 告诉 Electron 连接地址。
    """
    from pc_agent.api_server import GuardianAPIServer
    from pc_agent.bridge import GuardianBridge

    logger = logger or logging.getLogger(__name__)
    electron_cmd = _electron_command()
    if not electron_cmd:
        logger.error("前端未安装：请在 ui 目录执行 npm install && npm run build")
        return 1
    if not _has_ui_build():
        logger.error("前端未构建：请在 ui 目录执行 npm run build（开发模式：npm run dev）")
        return 1

    bridge = GuardianBridge(controller, logger)
    bridge.warm_up()
    server = GuardianAPIServer(bridge, host="127.0.0.1", port=0).start()
    env = os.environ.copy()
    env["GUARDIAN_API_URL"] = server.url
    try:
        popen_kwargs = {
            "cwd": str(_UI_DIR.parent),
            "env": env,
        }
        if sys.platform == "win32":
            # 父进程若从后台/隐藏控制台启动，Electron 会继承 SW_HIDE/SW_SHOWMINIMIZED，
            # 导致第一屏窗口最小化到屏幕外；显式指定正常显示。
            startupinfo = subprocess.STARTUPINFO()
            startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            startupinfo.wShowWindow = 1  # SW_SHOWNORMAL
            popen_kwargs["startupinfo"] = startupinfo
        proc = subprocess.Popen([*electron_cmd, str(_UI_DIR)], **popen_kwargs)
        return int(proc.wait())
    except Exception as e:  # noqa: BLE001
        logger.error("启动桌面界面失败: %s", e)
        return 1
    finally:
        server.stop()
