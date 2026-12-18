#!/usr/bin/env python3
"""
AI 网络安全管家 - 桌面端入口
AI Network Security Guardian - Desktop Entry Point

默认启动 Electron 桌面端（Python 侧作为本地后端运行）：
  * `python pc_agent/main.py`                 启动桌面界面
  * `python pc_agent/main.py --api-server`    内部后端服务（Electron 自动拉起）

模块边界：
  * controller.py        GuardianController（监控引擎）
  * logging_setup.py     日志配置
  * desktop_launcher.py  Electron 启动器
  * api_server.py        HTTP/NDJSON 接口层
  * bridge.py            UI ↔ Controller / AgentCore 桥接层
  * llm_settings.py      模型供应商配置读写
"""
from __future__ import annotations

import argparse
import signal
import sys
import threading
import time
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from pc_agent.controller import (  # noqa: E402
    GuardianController,
    check_admin_privileges,
    startup_lockdown_check,
)
from pc_agent.desktop_launcher import (  # noqa: E402
    HAS_GUI,
    _has_ui_build,
    run_gui,
)
from pc_agent.logging_setup import setup_logging  # noqa: E402,F401 (兼容旧导入)


def main():
    parser = argparse.ArgumentParser(
        description='🛡️ AI 网络安全管家 - 桌面端',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
使用示例:
  python pc_agent/main.py                     # 启动桌面界面
  python pc_agent/main.py --config my.yaml   # 使用自定义配置
  python pc_agent/main.py --api-server       # 内部后端服务（Electron 自动拉起）
        """
    )
    parser.add_argument('--config', '-c', help='配置文件路径', default=None)
    parser.add_argument('--api-server', action='store_true',
                        help='内部后端服务（NDJSON 流式 API，供 Electron 自动启动）')
    parser.add_argument('--api-port', type=int, default=8765,
                        help='--api-server 监听端口（默认 8765；0 表示自动选择）')
    args = parser.parse_args()

    controller = GuardianController(config_path=args.config)

    # 管理员权限检查
    check_admin_privileges(controller.logger)

    # 启动熔断（opt-in）：开了 agent.lockdown_on_critical 就在这里挡住
    fatal = startup_lockdown_check(controller.config)
    if fatal:
        print()
        print("  \033[31m🚫 启动已中止：自检发现严重问题，且已开启熔断\033[0m")
        for issue in fatal[:8]:
            print(f"     🔴 {issue.get('issue') or issue.get('file') or issue}")
        print()
        print("     确认无误后：把配置里的 agent.lockdown_on_critical 改回 false；")
        print("     若只是改过代码导致基线过期，运行 python generate_integrity_manifest.py")
        print("     重建基线即可。")
        print()
        sys.exit(2)

    # 内部后端服务（Electron 直接调用 / 自动化 / 无头调试）
    if args.api_server:
        from pc_agent.api_server import GuardianAPIServer
        from pc_agent.bridge import GuardianBridge

        controller.start_monitors()
        bridge = GuardianBridge(controller, controller.logger, config_path=args.config)
        bridge.warm_up()
        server = GuardianAPIServer(bridge, host="127.0.0.1", port=args.api_port).start()
        print(f"GUARDIAN_API_LISTENING {server.url}", flush=True)

        stop_event = threading.Event()

        def _handle_signal(sig, frame):
            stop_event.set()

        signal.signal(signal.SIGINT, _handle_signal)
        signal.signal(signal.SIGTERM, _handle_signal)
        try:
            while not stop_event.is_set():
                time.sleep(0.5)
        finally:
            server.stop()
            controller.stop()
        return

    # 默认：Electron 桌面界面（Vue 3 + Vite）
    if not HAS_GUI:
        print("❌ 前端未安装。请在 ui 目录运行: npm install && npm run build")
        sys.exit(1)
    if not _has_ui_build():
        print("❌ 前端未构建。请在 ui 目录运行: npm run build（开发模式: npm run dev）")
        sys.exit(1)
    controller.start_monitors()
    exit_code = run_gui(controller, controller.logger)
    controller.stop()
    sys.exit(exit_code)


if __name__ == '__main__':
    main()
