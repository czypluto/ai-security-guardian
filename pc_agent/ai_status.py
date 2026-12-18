"""
AI 状态追踪模块 —— 实时反映安全管家自身 Agent 的工作状态。

状态来源只有一处：AgentCore 会话开始/结束时显式上报（见
``pc_agent/api_server.py`` 的 ``ChatSession``）。**不再扫描系统进程**——
那会把正在运行的 Claude Code / 其他 AI 工具误判成守门程序自己在工作。
"""

import logging
from typing import Dict


class AIStatusTracker:
    """追踪安全管家自己的 AI 会话状态，供桌面界面 / 系统托盘展示。"""

    def __init__(self, config: dict, logger: logging.Logger):
        self.config = config
        self.logger = logger
        self._activity: Dict = {'status': 'idle', 'task': '', 'progress': 0}

    def get_status(self) -> Dict:
        return dict(self._activity)

    def set_activity(self, status: str, task: str = '', progress: int = 0):
        """由 Agent 会话显式上报当前状态（working / idle）。"""
        self._activity = {
            'status': status or 'idle',
            'task': task or '',
            'progress': int(progress or 0),
        }

    # 兼容旧调用名
    def set_status(self, status: str, task: str = '', progress: int = 0):
        self.set_activity(status, task=task, progress=progress)

