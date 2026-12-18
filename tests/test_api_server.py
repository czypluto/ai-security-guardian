"""测试 pc_agent/api_server.py：本地 HTTP/NDJSON 后端与审批握手。

Electron 前端只通过这套 HTTP API 与 Python 通信，所以这里覆盖：
  * 流式对话事件与 done 契约；
  * 审批中断 -> HTTP approval -> 恢复的跨线程握手；
  * 取消/超时 fail-closed；
  * 历史会话、快捷报告、自描述 /api 等端点。
"""
from __future__ import annotations

import http.client
import json
import threading
import time
from types import SimpleNamespace

import pytest

from pc_agent.api_server import (
    ChatBusyError,
    GuardianAPIServer,
    GuardianBridge,
)

PAYLOAD = {
    "kind": "approval_request",
    "tool": "run_command",
    "arguments": {"command": "ipconfig"},
    "risk_level": "caution",
    "tool_call_id": "c1",
    "message": "是否允许执行 run_command?",
}


class _FakeLLM:
    def __init__(self, available_count=1):
        self.available_count = available_count


class _FakeController:
    def __init__(self, llm_available=1):
        self.state = {
            "sec_level": "safe",
            "threat_count": 0,
            "active_connections": 3,
            "suspicious_ips": 0,
            "net_status": "normal",
            "firewall_on": True,
            "defender_on": True,
            "cpu_usage": 12.0,
            "mem_usage": 40.0,
            "uptime": 100,
            "messages": ["一切正常"],
            "ai_status": "idle",
            "ai_task": "",
            "ai_progress": 0,
        }
        self.llm = _FakeLLM(llm_available)
        self.firewall = SimpleNamespace(check=lambda: {
            "firewall_on": True, "defender_on": True,
            "firewall_profiles": {"Domain": True, "Private": True, "Public": True},
            "defender_details": {"RealTimeProtectionEnabled": True,
                                 "BehaviorMonitorEnabled": True,
                                 "AntispywareEnabled": True},
        })
        self.process = SimpleNamespace(
            cpu_threshold=80,
            scan=lambda: {"suspicious_count": 0, "suspicious_details": [],
                          "high_cpu_details": []},
        )
        self.network = SimpleNamespace(get_listening_ports=lambda: [80, 443])

    def get_state(self):
        return dict(self.state)

    def get_logs(self, lines=100):
        return [f"log-{i}" for i in range(lines)]


class _FakeMessage:
    def __init__(self, type_, content="", **kw):
        self.type = type_
        self.content = content
        self.tool_calls = kw.get("tool_calls", [])
        self.name = kw.get("name", "")


class _FakeAgent:
    """可脚本化的 AgentCore 替身。"""

    def __init__(self, events=None, *, before_events=None, after_events=None,
                 approval_payload=None, llm_available=1):
        self._events = list(events or [])
        self._before = list(before_events or [])
        self._after = list(after_events or [])
        self._approval_payload = approval_payload
        self.llm = _FakeLLM(llm_available)
        self.approval_callback = None
        self.ephemeral_args = []
        self.messages_sent = []
        self.conversation_id = "conv-test"
        self.config = SimpleNamespace(approval_timeout_seconds=300)
        self.last_decision = None
        self.save_calls = 0
        self.clear_calls = 0
        self.opened = []
        self.deleted = []

    def run_stream(self, message, ephemeral=False):
        self.messages_sent.append(message)
        self.ephemeral_args.append(ephemeral)
        if self._approval_payload is not None:
            yield from self._before
            self.last_decision = self.approval_callback(dict(self._approval_payload))
            yield {"type": "text",
                   "content": "allowed" if self.last_decision.get("approved") else "denied"}
            yield from self._after
            return
        yield from self._events

    def summary(self):
        return {"model": "test/model", "subagents": 12}

    def list_conversations(self):
        return [{"conversation_id": "conv-1", "title": "防火墙检查",
                 "updated_at": "2026-10-23T00:00:00", "message_count": 2}]

    def open_conversation(self, conversation_id):
        if conversation_id != "conv-1":
            raise KeyError(f"未知会话: {conversation_id}")
        self.opened.append(conversation_id)
        return [
            _FakeMessage("human", "检查防火墙"),
            _FakeMessage("ai", "", tool_calls=[{"name": "check_firewall", "args": {}}]),
            _FakeMessage("tool", '{"firewall_on": true}', name="check_firewall"),
            _FakeMessage("ai", "防火墙已开启"),
        ]

    def save_conversation(self):
        self.save_calls += 1
        return f"kb-{self.save_calls}"

    def delete_conversation(self, conversation_id):
        if conversation_id != "conv-1":
            raise KeyError(f"未知会话: {conversation_id}")
        self.deleted.append(conversation_id)
        return True

    def clear_conversation(self):
        self.clear_calls += 1
        self.conversation_id = f"conv-new-{self.clear_calls}"


def _request(port, method, path, body=None, timeout=5.0):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    conn.request(method, path, body=data, headers=headers)
    resp = conn.getresponse()
    raw = resp.read()
    status = resp.status
    headers_out = {k.lower(): v for k, v in resp.getheaders()}
    conn.close()
    return status, headers_out, raw


def _json_request(port, method, path, body=None):
    status, headers, raw = _request(port, method, path, body)
    return status, json.loads(raw.decode("utf-8")) if raw else None


def _stream_request(port, method, path, body=None):
    """读一条 NDJSON 流并解析成事件列表。"""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    conn.request(method, path, body=data, headers=headers)
    resp = conn.getresponse()
    status = resp.status
    events = []
    if status == 200:
        for line in resp:
            line = line.decode("utf-8").strip()
            if line:
                events.append(json.loads(line))
    else:
        raw = resp.read()
        events = json.loads(raw.decode("utf-8")) if raw else None
    conn.close()
    return status, events


@pytest.fixture
def server_factory():
    servers = []

    def _start(bridge):
        srv = GuardianAPIServer(bridge, host="127.0.0.1", port=0).start()
        servers.append(srv)
        return srv

    try:
        yield _start
    finally:
        for srv in servers:
            srv.stop()


# ---- Bridge / ChatSession（不经过 HTTP）----

class TestBridgeChatSession:
    def test_chat_reports_working_then_idle(self):
        controller = _FakeController()
        activities = []
        controller.set_ai_activity = lambda status, task="", progress=0: activities.append(
            (status, task))
        agent = _FakeAgent([{"type": "text", "content": "ok"}])
        bridge = GuardianBridge(controller, agent=agent)
        list(bridge.open_chat("你好").events())
        assert activities[0][0] == "working"
        assert activities[-1][0] == "idle"

    def test_streams_events_and_done(self):
        agent = _FakeAgent([
            {"type": "agent_start", "name": "network", "display_name": "网络威胁检测",
             "task": "扫描"},
            {"type": "text", "content": "安"},
            {"type": "text", "content": "全"},
        ])
        bridge = GuardianBridge(_FakeController(), agent=agent)
        session = bridge.open_chat("状态如何")
        events = list(session.events())

        texts = [e["content"] for e in events if e.get("type") == "text"]
        assert texts == ["安", "全"]
        assert events[0]["type"] == "agent_start"
        done = events[-1]
        assert done["type"] == "done"
        assert done["ok"] is True
        assert done["conversation_id"] == "conv-test"
        assert agent.approval_callback is None, "跑完后必须摘掉回调"
        assert not bridge.busy

    def test_ephemeral_flag_reaches_agent(self):
        agent = _FakeAgent([{"type": "text", "content": "报告"}])
        bridge = GuardianBridge(_FakeController(), agent=agent)
        session = bridge.open_chat("生成报告", ephemeral=True)
        list(session.events())
        assert agent.ephemeral_args == [True]

    def test_busy_rejects_second_chat(self):
        gate = threading.Event()

        class BlockingAgent(_FakeAgent):
            def run_stream(self, message, ephemeral=False):
                gate.wait(5)
                yield {"type": "text", "content": "ok"}

        agent = BlockingAgent()
        bridge = GuardianBridge(_FakeController(), agent=agent)
        session = bridge.open_chat("first")
        try:
            with pytest.raises(ChatBusyError):
                bridge.open_chat("second")
        finally:
            gate.set()
            list(session.events())

    def test_agent_error_becomes_error_event(self):
        agent = _FakeAgent([{"type": "error", "content": "API rate limit"}])
        bridge = GuardianBridge(_FakeController(), agent=agent)
        events = list(bridge.open_chat("x").events())
        assert any(e["type"] == "error" and "rate limit" in e["content"] for e in events)
        assert events[-1]["ok"] is False

    def test_controller_state_and_logs(self):
        bridge = GuardianBridge(_FakeController(), agent=_FakeAgent())
        assert bridge.state()["sec_level"] == "safe"
        assert bridge.logs(3) == ["log-0", "log-1", "log-2"]

    def test_conversation_dto_mapping(self):
        bridge = GuardianBridge(_FakeController(), agent=_FakeAgent())
        data = bridge.open_conversation("conv-1")
        roles = [m["role"] for m in data["messages"]]
        assert roles == ["user", "assistant", "tool", "assistant"]
        assert data["messages"][1]["tool_calls"][0]["name"] == "check_firewall"
        assert data["messages"][2]["name"] == "check_firewall"
        assert data["messages"][3]["content"] == "防火墙已开启"


# ---- HTTP endpoints ----

class TestHTTPEndpoints:
    def test_catalog_and_health(self, server_factory):
        srv = server_factory(GuardianBridge(_FakeController(), agent=_FakeAgent()))
        status, catalog = _json_request(srv.port, "GET", "/api")
        assert status == 200
        paths = {e["path"] for e in catalog["endpoints"]}
        assert {"/api/state", "/api/chat", "/api/chat/approval", "/api/quick"} <= paths
        assert "approval_request" in catalog["stream_event_types"]
        status, health = _json_request(srv.port, "GET", "/api/health")
        assert status == 200 and health == {"ok": True}

    def test_state_logs_agent_status(self, server_factory):
        agent = _FakeAgent()
        srv = server_factory(GuardianBridge(_FakeController(), agent=agent))
        status, state = _json_request(srv.port, "GET", "/api/state")
        assert status == 200 and state["sec_level"] == "safe"
        status, logs = _json_request(srv.port, "GET", "/api/logs?lines=2")
        assert status == 200 and logs["lines"] == ["log-0", "log-1"]
        status, info = _json_request(srv.port, "GET", "/api/agent/status")
        assert status == 200
        assert info["ready"] is True and info["llm_available"] == 1
        assert info["conversation_id"] == "conv-test"

    def test_conversation_endpoints(self, server_factory):
        agent = _FakeAgent()
        srv = server_factory(GuardianBridge(_FakeController(), agent=agent))

        status, data = _json_request(srv.port, "GET", "/api/conversations")
        assert status == 200 and data["conversations"][0]["conversation_id"] == "conv-1"

        status, data = _json_request(
            srv.port, "POST", "/api/conversations/open", {"conversation_id": "conv-1"})
        assert status == 200 and len(data["messages"]) == 4

        status, data = _json_request(
            srv.port, "POST", "/api/conversations/open", {"conversation_id": "missing"})
        assert status == 404

        status, data = _json_request(
            srv.port, "POST", "/api/conversations/new", {"save": True})
        assert status == 200
        assert data["saved"] == "kb-1" and data["conversation_id"] == "conv-new-1"
        assert agent.clear_calls == 1

        status, data = _json_request(srv.port, "POST", "/api/conversations/save")
        assert status == 200 and data["saved"] == "kb-2"

        status, data = _json_request(
            srv.port, "POST", "/api/conversations/delete",
            {"conversation_id": "conv-1"})
        assert status == 200 and data == {"deleted": True, "conversation_id": "conv-1"}
        assert agent.deleted == ["conv-1"]

        status, data = _json_request(
            srv.port, "POST", "/api/conversations/delete",
            {"conversation_id": "missing"})
        assert status == 404
        status, data = _json_request(
            srv.port, "POST", "/api/conversations/delete", {})
        assert status == 400

    def test_chat_validation_and_streaming(self, server_factory):
        agent = _FakeAgent([
            {"type": "agent_start", "name": "network", "display_name": "网络威胁检测",
             "task": "扫描"},
            {"type": "tool_start", "name": "scan_network", "arguments": {}},
            {"type": "tool_result", "name": "scan_network", "result": '{"ok": true}'},
            {"type": "agent_end", "name": "network", "display_name": "网络威胁检测",
             "summary": "正常"},
            {"type": "text", "content": "完成"},
        ])
        srv = server_factory(GuardianBridge(_FakeController(), agent=agent))

        status, _ = _json_request(srv.port, "POST", "/api/chat", {"message": ""})
        assert status == 400

        status, events = _stream_request(srv.port, "POST", "/api/chat", {"message": "扫描"})
        assert status == 200
        assert [e["type"] for e in events] == [
            "agent_start", "tool_start", "tool_result", "agent_end", "text", "done"]
        assert events[-1]["ok"] is True

    def test_chat_busy_returns_409(self, server_factory):
        gate = threading.Event()

        class BlockingAgent(_FakeAgent):
            def run_stream(self, message, ephemeral=False):
                gate.wait(5)
                yield {"type": "text", "content": "ok"}

        srv = server_factory(GuardianBridge(_FakeController(), agent=BlockingAgent()))
        result = {}

        def _first():
            result["status"], result["events"] = _stream_request(
                srv.port, "POST", "/api/chat", {"message": "first"})

        t = threading.Thread(target=_first, daemon=True)
        t.start()
        time.sleep(0.2)
        status, body = _json_request(srv.port, "POST", "/api/chat", {"message": "second"})
        assert status == 409 and body["error"] == "chat_busy"
        gate.set()
        t.join(timeout=5)
        assert result["status"] == 200

    def test_quick_local_action_streams_report(self, server_factory):
        srv = server_factory(GuardianBridge(_FakeController(), agent=_FakeAgent()))
        status, events = _stream_request(srv.port, "POST", "/api/quick", {"action": "scan"})
        assert status == 200
        assert events[0]["type"] == "text" and "快速扫描" in events[0]["content"]
        assert events[-1]["type"] == "done"

        status, body = _json_request(srv.port, "POST", "/api/quick", {"action": "nope"})
        assert status == 400

    def test_quick_fix_without_llm_returns_local_advice(self, server_factory):
        controller = _FakeController(llm_available=0)
        controller.state["firewall_on"] = False
        srv = server_factory(GuardianBridge(controller, agent=_FakeAgent()))
        status, events = _stream_request(srv.port, "POST", "/api/quick", {"action": "fix"})
        assert status == 200
        text = "\n".join(e.get("content", "") for e in events if e["type"] == "text")
        assert "防火墙已关闭" in text and "开启防火墙" in text
        assert events[-1]["type"] == "done"


# ---- 审批握手（HTTP 跨线程）----

class TestApprovalHandshakeHTTP:
    def _start_stream_in_thread(self, port, body):
        box = {"events": [], "approval": None, "done": threading.Event()}

        def _reader():
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
            data = json.dumps(body).encode("utf-8")
            conn.request("POST", "/api/chat", body=data,
                         headers={"Content-Type": "application/json"})
            resp = conn.getresponse()
            for line in resp:
                line = line.decode("utf-8").strip()
                if not line:
                    continue
                event = json.loads(line)
                box["events"].append(event)
                if event.get("type") == "approval_request":
                    box["approval"] = event
            conn.close()
            box["done"].set()

        t = threading.Thread(target=_reader, daemon=True)
        t.start()
        return t, box

    def test_approval_approved_resumes_stream(self, server_factory):
        agent = _FakeAgent(
            before_events=[{"type": "text", "content": "准备执行"}],
            after_events=[{"type": "text", "content": " 完成"}],
            approval_payload=PAYLOAD,
        )
        srv = server_factory(GuardianBridge(_FakeController(), agent=agent))
        t, box = self._start_stream_in_thread(srv.port, {"message": "跑 ipconfig"})

        deadline = time.time() + 5
        while box["approval"] is None and time.time() < deadline:
            time.sleep(0.02)
        assert box["approval"] is not None, "审批请求没有发出"
        approval = box["approval"]
        assert approval["payload"]["tool"] == "run_command"
        assert approval["payload"]["arguments"] == {"command": "ipconfig"}

        status, data = _json_request(
            srv.port, "POST", "/api/chat/approval",
            {"request_id": approval["request_id"], "approved": True, "reason": "ui_user"})
        assert status == 200 and data == {"ok": True}

        t.join(timeout=5)
        assert not t.is_alive()
        assert agent.last_decision["approved"] is True
        assert agent.last_decision["reason"] == "ui_user"
        assert agent.approval_callback is None
        types = [e["type"] for e in box["events"]]
        assert types == ["text", "approval_request", "text", "text", "done"]
        texts = "".join(e.get("content", "") for e in box["events"] if e["type"] == "text")
        assert "准备执行" in texts and "allowed" in texts and "完成" in texts

    def test_denial_defaults_to_denied(self, server_factory):
        agent = _FakeAgent(approval_payload=PAYLOAD)
        srv = server_factory(GuardianBridge(_FakeController(), agent=agent))
        t, box = self._start_stream_in_thread(srv.port, {"message": "跑一下"})
        deadline = time.time() + 5
        while box["approval"] is None and time.time() < deadline:
            time.sleep(0.02)
        approval = box["approval"]
        # 不传 approved -> 默认拒绝
        status, _ = _json_request(
            srv.port, "POST", "/api/chat/approval",
            {"request_id": approval["request_id"]})
        assert status == 200
        t.join(timeout=5)
        assert agent.last_decision["approved"] is False
        assert agent.last_decision["reason"] == "gui_denied"

    def test_unknown_request_id_returns_404(self, server_factory):
        srv = server_factory(GuardianBridge(_FakeController(), agent=_FakeAgent()))
        status, data = _json_request(
            srv.port, "POST", "/api/chat/approval",
            {"request_id": "nope", "approved": True})
        assert status == 404 and data["error"] == "unknown_request"

    def test_cancel_interrupts_approval_wait(self, server_factory):
        agent = _FakeAgent(approval_payload=PAYLOAD)
        srv = server_factory(GuardianBridge(_FakeController(), agent=agent))
        t, box = self._start_stream_in_thread(srv.port, {"message": "跑一下"})
        deadline = time.time() + 5
        while box["approval"] is None and time.time() < deadline:
            time.sleep(0.02)
        status, data = _json_request(srv.port, "POST", "/api/chat/cancel", {})
        assert status == 200 and data == {"ok": True}
        t.join(timeout=5)
        assert agent.last_decision["approved"] is False
        assert agent.last_decision["reason"] == "cancelled"
        done = [e for e in box["events"] if e["type"] == "done"][0]
        assert done["cancelled"] is True and done["ok"] is False

    def test_approval_timeout_fails_closed(self, server_factory):
        agent = _FakeAgent(approval_payload=PAYLOAD)
        bridge = GuardianBridge(_FakeController(), agent=agent, approval_timeout=0.2)
        srv = server_factory(bridge)
        status, events = _stream_request(srv.port, "POST", "/api/chat", {"message": "跑"})
        assert status == 200
        assert agent.last_decision == {"approved": False, "reason": "approval_timeout"}
        assert any(e["type"] == "approval_request" for e in events)


# ---- LLM 设置（界面 API Key 配置入口）----

class TestLLMSettings:
    def _bridge(self, tmp_path, monkeypatch, controller=None):
        for key in ("DEEPSEEK_API_KEY", "CUSTOM_LLM_API_KEY"):
            monkeypatch.delenv(key, raising=False)
        controller = controller or _FakeController(llm_available=0)
        cfg_path = tmp_path / "config.yaml"
        env_path = tmp_path / ".env"

        def reload_llm():
            from agent.config import AgentConfig
            cfg = AgentConfig.from_config_file(str(cfg_path))
            controller.llm.available_count = len(cfg.providers)
            return len(cfg.providers)

        controller.reload_llm = reload_llm
        bridge = GuardianBridge(
            controller, config_path=str(cfg_path), env_path=str(env_path),
            agent=_FakeAgent(),
        )
        return bridge, controller, cfg_path, env_path

    def test_get_lists_unconfigured_providers(self, server_factory, tmp_path, monkeypatch):
        bridge, *_ = self._bridge(tmp_path, monkeypatch)
        srv = server_factory(bridge)
        status, data = _json_request(srv.port, "GET", "/api/settings/llm")
        assert status == 200
        names = [p["name"] for p in data["providers"]]
        assert names == ["deepseek", "custom"]
        assert all(p["configured"] is False for p in data["providers"])
        custom = next(p for p in data["providers"] if p["name"] == "custom")
        assert custom["custom"] is True
        assert custom["default_model"] == ""
        assert data["llm_available"] == 0

    def test_save_writes_env_and_yaml_and_hot_reloads(
            self, server_factory, tmp_path, monkeypatch):
        bridge, controller, cfg_path, env_path = self._bridge(tmp_path, monkeypatch)
        env_path.write_text("FOO=bar\nDEEPSEEK_API_KEY=old-key\n", encoding="utf-8")
        srv = server_factory(bridge)

        status, data = _json_request(
            srv.port, "POST", "/api/settings/llm",
            {"provider": "deepseek", "api_key": "sk-secret-1234",
             "model": "deepseek-chat"},
        )
        assert status == 200
        assert data["ok"] is True
        assert data["llm_available"] == 1
        deepseek = next(p for p in data["providers"] if p["name"] == "deepseek")
        assert deepseek["configured"] is True
        assert deepseek["key_hint"] == "…1234"
        assert "sk-secret-1234" not in json.dumps(data, ensure_ascii=False)

        env_text = env_path.read_text(encoding="utf-8")
        assert "FOO=bar" in env_text
        assert "DEEPSEEK_API_KEY=sk-secret-1234" in env_text
        assert "old-key" not in env_text

        import yaml
        cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
        assert cfg["llm"]["enabled"] is True
        assert cfg["llm"]["deepseek"]["enabled"] is True
        assert cfg["llm"]["deepseek"]["api_key"] == "${DEEPSEEK_API_KEY}"
        assert cfg["llm"]["deepseek"]["model"] == "deepseek-chat"
        assert controller.llm.available_count == 1
        assert bridge.agent is None, "保存后应重建 AgentCore 以使用新配置"

        status, status_data = _json_request(srv.port, "GET", "/api/settings/llm")
        assert status == 200
        assert status_data["llm_available"] == 1

    def test_save_custom_provider_with_all_params(
            self, server_factory, tmp_path, monkeypatch):
        bridge, controller, cfg_path, env_path = self._bridge(tmp_path, monkeypatch)
        srv = server_factory(bridge)

        status, data = _json_request(
            srv.port, "POST", "/api/settings/llm",
            {"provider": "custom", "api_key": "sk-custom-5678",
             "base_url": "https://llm.example.com/v1/chat/completions",
             "model": "my-model", "max_tokens": "2048",
             "temperature": "0.3", "timeout": "45"},
        )
        assert status == 200
        assert data["ok"] is True
        assert data["llm_available"] == 1
        custom = next(p for p in data["providers"] if p["name"] == "custom")
        assert custom["configured"] is True
        assert custom["base_url"] == "https://llm.example.com/v1"
        assert custom["model"] == "my-model"
        assert custom["max_tokens"] == 2048
        assert custom["temperature"] == 0.3
        assert custom["timeout"] == 45
        assert custom["key_hint"] == "…5678"
        assert "sk-custom-5678" not in json.dumps(data, ensure_ascii=False)

        env_text = env_path.read_text(encoding="utf-8")
        assert "CUSTOM_LLM_API_KEY=sk-custom-5678" in env_text

        import yaml
        cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
        custom_cfg = cfg["llm"]["custom"]
        assert custom_cfg["enabled"] is True
        assert custom_cfg["api_key"] == "${CUSTOM_LLM_API_KEY}"
        assert custom_cfg["base_url"] == "https://llm.example.com/v1"
        assert custom_cfg["model"] == "my-model"
        assert custom_cfg["max_tokens"] == 2048
        assert custom_cfg["temperature"] == 0.3
        assert custom_cfg["timeout"] == 45
        assert controller.llm.available_count == 1
        assert bridge.agent is None

    def test_switching_provider_promotes_selected_to_primary(
            self, server_factory, tmp_path, monkeypatch):
        bridge, controller, cfg_path, _ = self._bridge(tmp_path, monkeypatch)
        srv = server_factory(bridge)
        _json_request(srv.port, "POST", "/api/settings/llm",
                      {"provider": "deepseek", "api_key": "sk-deep-secret"})
        status, data = _json_request(
            srv.port, "POST", "/api/settings/llm",
            {"provider": "custom", "api_key": "sk-custom-secret",
             "base_url": "https://llm.example.com/v1", "model": "my-model"})
        assert status == 200
        custom = next(p for p in data["providers"] if p["name"] == "custom")
        deepseek = next(p for p in data["providers"] if p["name"] == "deepseek")
        assert custom["priority"] == 0
        assert deepseek["priority"] >= 1

        from agent.config import AgentConfig
        cfg = AgentConfig.from_config_file(str(cfg_path))
        assert [p.name for p in cfg.providers] == ["custom", "deepseek"]

    def test_validation_errors(self, server_factory, tmp_path, monkeypatch):
        bridge, *_ = self._bridge(tmp_path, monkeypatch)
        srv = server_factory(bridge)
        status, body = _json_request(
            srv.port, "POST", "/api/settings/llm",
            {"provider": "unknown", "api_key": "k"})
        assert status == 400
        status, body = _json_request(
            srv.port, "POST", "/api/settings/llm",
            {"provider": "deepseek", "api_key": "  "})
        assert status == 400
        # 自定义必填项与参数范围校验
        bad_bodies = [
            {"provider": "custom", "api_key": "k", "model": "m"},  # 缺 base_url
            {"provider": "custom", "api_key": "k", "base_url": "https://x"},  # 缺 model
            {"provider": "custom", "api_key": "k", "base_url": "ftp://x", "model": "m"},
            {"provider": "custom", "api_key": "k", "base_url": "https://x",
             "model": "m", "max_tokens": "0"},
            {"provider": "custom", "api_key": "k", "base_url": "https://x",
             "model": "m", "temperature": "3"},
            {"provider": "custom", "api_key": "k", "base_url": "https://x",
             "model": "m", "timeout": "abc"},
        ]
        for body in bad_bodies:
            status, _ = _json_request(srv.port, "POST", "/api/settings/llm", body)
            assert status == 400, body
