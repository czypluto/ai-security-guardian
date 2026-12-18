"""AI 工作状态只反映安全管家自己的 Agent 会话，不扫描外部 AI 进程。"""
from __future__ import annotations

import logging
import threading

from pc_agent.ai_status import AIStatusTracker


def test_default_status_is_idle():
    tracker = AIStatusTracker({}, logging.getLogger("test"))
    assert tracker.get_status() == {"status": "idle", "task": "", "progress": 0}


def test_set_activity_updates_status_and_returns_copy():
    tracker = AIStatusTracker({}, logging.getLogger("test"))
    tracker.set_activity("working", "对话: 扫描网络", 30)
    status = tracker.get_status()
    assert status == {"status": "working", "task": "对话: 扫描网络", "progress": 30}
    status["status"] = "mutated"
    assert tracker.get_status()["status"] == "working"


def test_external_ai_processes_do_not_mark_guardian_working(monkeypatch):
    """回归：系统里跑着 Claude/OpenAI 进程不能算安全管家自己在工作。"""
    import psutil

    class FakeProc:
        info = {
            "pid": 1234,
            "name": "claude.exe",
            "cmdline": ["claude", "--model", "claude-sonnet"],
            "cpu_percent": 99.0,
        }

    monkeypatch.setattr(psutil, "process_iter", lambda *a, **k: [FakeProc()])
    tracker = AIStatusTracker({}, logging.getLogger("test"))
    assert tracker.get_status()["status"] == "idle"


def test_controller_set_ai_activity_updates_state():
    from pc_agent.main import GuardianController

    controller = object.__new__(GuardianController)
    controller.state = {"ai_status": "idle", "ai_task": "", "ai_progress": 0}
    controller.state_lock = threading.Lock()
    controller.logger = logging.getLogger("test")
    controller.ai_tracker = AIStatusTracker({}, controller.logger)

    controller.set_ai_activity("working", "对话: 测试", 10)
    assert controller.state["ai_status"] == "working"
    assert controller.state["ai_task"] == "对话: 测试"
    assert controller.state["ai_progress"] == 10

    controller.set_ai_activity("idle", "")
    assert controller.state["ai_status"] == "idle"
