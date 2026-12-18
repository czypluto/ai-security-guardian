"""Local HTTP + NDJSON backend for the Vue/Electron desktop UI.

设计目标（AX / DX / UX 三合一）：
  * **零新增 Python 依赖**：只用标准库 ThreadingHTTPServer；
  * **一个 API 同时服务人和 Agent**：GET /api 自描述全部端点与事件契约，
    curl / 自动化脚本 / Electron 渲染进程看到的是同一套稳定 JSON；
  * **流式对话用 NDJSON**（每行一个 JSON 事件），事件类型与 AgentCore.run_stream
    的既有契约一致，另加 ``approval_request`` / ``done``；
  * 审批走独立的 POST /api/chat/approval，默认 fail-closed（拒绝/超时都算拒绝）。

端点见 ``API_CATALOG``。
"""
from __future__ import annotations

import json
import logging
import queue
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Generator, Optional
from urllib.parse import parse_qs, urlparse

# 允许以脚本 / 包两种方式导入时都能找到 repo root
_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from pc_agent.quick_actions import (  # noqa: E402
    NO_ISSUES_ADVICE,
    SECURITY_REPORT_PROMPT,
    collect_issues,
    fix_advice_prompt,
    local_fix_advice,
    quick_scan_report,
    security_report_preface,
    virus_check_report,
    vuln_check_report,
)

logger = logging.getLogger("Guardian.API")

QUICK_ACTIONS = ("scan", "virus", "vuln", "report", "fix")
AGENT_QUICK_ACTIONS = ("report", "fix")


class BridgeError(RuntimeError):
    """Bridge 层可预期的业务错误（HTTP 层映射为 503）。"""


class ChatBusyError(BridgeError):
    """已有对话流在进行中（HTTP 层映射为 409）。"""


class NotFoundError(BridgeError):
    """未知 conversation_id / request_id（HTTP 层映射为 404）。"""


# ---- 会话（一次流式对话 / 一次性 Agent 任务）----

class ChatSession:
    """驱动 AgentCore.run_stream，并把事件放到队列供 HTTP 流消费。

    审批回调在 driver 线程里同步阻塞等前端 POST 决策；通过队列把
    ``approval_request`` 事件发出去，避免 HTTP 流卡死。
    """

    def __init__(self, bridge: "GuardianBridge", agent, message: str,
                 ephemeral: bool = False, timeout: Optional[float] = None):
        self.bridge = bridge
        self.agent = agent
        self.message = message
        self.ephemeral = ephemeral
        self._queue: "queue.Queue[dict]" = queue.Queue()
        self._cancelled = threading.Event()
        self._lock = threading.Lock()
        self._pending: dict[str, dict] = {}
        self._thread: Optional[threading.Thread] = None
        self._started = False
        if timeout is None:
            cfg = getattr(agent, "config", None)
            timeout = getattr(cfg, "approval_timeout_seconds", 300) if cfg else 300
        try:
            self._timeout = float(timeout) if timeout and float(timeout) > 0 else 0.0
        except (TypeError, ValueError):
            self._timeout = 300.0

    @property
    def waiting_for_approval(self) -> bool:
        with self._lock:
            return bool(self._pending)

    def start(self):
        if self._started:
            return self
        self._started = True
        self._thread = threading.Thread(
            target=self._run, name="GuardianChatSession", daemon=True)
        self._thread.start()
        return self

    def events(self) -> Generator[dict, None, None]:
        self.start()
        while True:
            item = self._queue.get()
            yield item
            if item.get("type") == "done":
                break

    def submit_approval(self, request_id: str, decision: dict) -> bool:
        with self._lock:
            entry = self._pending.get(request_id)
            if entry is None:
                return False
            entry["decision"] = {
                "approved": bool(decision.get("approved", False)),
                "reason": str(decision.get("reason") or
                              ("gui_user" if decision.get("approved") else "gui_denied")),
            }
            entry["event"].set()
            return True

    def cancel(self):
        self._cancelled.set()
        with self._lock:
            pending = list(self._pending.values())
        for entry in pending:
            entry["decision"] = {"approved": False, "reason": "cancelled"}
            entry["event"].set()

    # ---- driver ----

    def _approval_callback(self, payload: dict) -> dict:
        request_id = uuid.uuid4().hex
        event = threading.Event()
        entry = {"event": event, "decision": None}
        with self._lock:
            self._pending[request_id] = entry
        self._queue.put({
            "type": "approval_request",
            "request_id": request_id,
            "payload": payload,
        })

        deadline = time.time() + self._timeout if self._timeout else None
        decision = None
        while not event.wait(0.25):
            if self._cancelled.is_set():
                decision = {"approved": False, "reason": "cancelled"}
                break
            if deadline is not None and time.time() > deadline:
                decision = {"approved": False, "reason": "approval_timeout"}
                break
        if decision is None:
            with self._lock:
                entry = self._pending.get(request_id, entry)
                decision = entry.get("decision") or {
                    "approved": False, "reason": "no_decision"}
            if self._cancelled.is_set() and decision.get("approved"):
                decision = {"approved": False, "reason": "cancelled"}
        with self._lock:
            self._pending.pop(request_id, None)
        return decision

    def _run(self):
        had_error = False
        try:
            try:
                self.agent.approval_callback = self._approval_callback
            except Exception:  # noqa: BLE001 - 测试替身可能不允许赋值
                pass
            for event in self.agent.run_stream(self.message, ephemeral=self.ephemeral):
                if self._cancelled.is_set():
                    break
                if not isinstance(event, dict):
                    continue
                if event.get("type") == "error":
                    had_error = True
                self._queue.put(dict(event))
        except Exception as e:  # noqa: BLE001 - 驱动线程异常必须变成事件，不能死锁 HTTP
            had_error = True
            logger.exception("chat session failed: %s", e)
            self._queue.put({"type": "error", "content": str(e)})
        finally:
            try:
                self.agent.approval_callback = None
            except Exception:  # noqa: BLE001
                pass
            with self._lock:
                for entry in self._pending.values():
                    entry["decision"] = {"approved": False, "reason": "cancelled"}
                    entry["event"].set()
                self._pending.clear()
            self._queue.put({
                "type": "done",
                "ok": not had_error and not self._cancelled.is_set(),
                "cancelled": self._cancelled.is_set(),
                "conversation_id": getattr(self.agent, "conversation_id", None),
            })
            self.bridge._session_finished(self)


# ---- Bridge ----

class GuardianBridge:
    """把 GuardianController + AgentCore 包装成 UI/Agent 可消费的稳定接口。"""

    def __init__(self, controller, logger: Optional[logging.Logger] = None,
                 config_path: Optional[str] = None, agent=None,
                 agent_factory=None, approval_timeout: Optional[float] = None):
        self.controller = controller
        self.logger = logger or logging.getLogger("Guardian.Bridge")
        self.config_path = config_path or str(Path(__file__).parent / "config.yaml")
        self._agent = agent
        self._agent_factory = agent_factory
        self._agent_lock = threading.Lock()
        self._agent_error = ""
        self._approval_timeout = approval_timeout
        self._session_lock = threading.Lock()
        self._active_session: Optional[ChatSession] = None
        self._warmup_started = False

    # ---- lifecycle / agent ----

    def set_agent(self, agent):
        with self._agent_lock:
            self._agent = agent
            self._agent_error = ""

    def warm_up(self):
        """后台预热 AgentCore（MCP 连接 / KB 加载可能耗时），不阻塞服务器启动。"""
        if self._agent is not None or self._warmup_started:
            return
        self._warmup_started = True

        def _worker():
            try:
                self.ensure_agent()
            except Exception as e:  # noqa: BLE001
                self.logger.debug("Agent warmup skipped: %s", e)

        threading.Thread(target=_worker, name="AgentWarmup", daemon=True).start()

    def _build_agent(self):
        if self._agent_factory is not None:
            return self._agent_factory()
        from agent.config import AgentConfig
        from agent.core import AgentCore
        from agent.knowledge_base import get_knowledge_base

        cfg = AgentConfig.from_config_file(self.config_path)
        cfg.approval_mode = "interactive"
        kb = None
        if cfg.knowledge_base_enabled:
            try:
                kb = get_knowledge_base(persist_dir=cfg.knowledge_base_dir or None)
            except Exception as e:  # noqa: BLE001 - KB 不可用不该阻止对话
                self.logger.warning("知识库初始化失败: %s", e)
        return AgentCore(cfg, knowledge_base=kb)

    def ensure_agent(self):
        if self._agent is not None:
            return self._agent
        with self._agent_lock:
            if self._agent is not None:
                return self._agent
            if self._agent_error:
                raise BridgeError(self._agent_error)
            try:
                self._agent = self._build_agent()
            except Exception as e:  # noqa: BLE001
                self._agent_error = str(e)
                self.logger.exception("Agent 初始化失败: %s", e)
                raise BridgeError(self._agent_error) from e
            return self._agent

    @property
    def agent(self):
        return self._agent

    @property
    def busy(self) -> bool:
        with self._session_lock:
            return self._active_session is not None

    def _session_finished(self, session: ChatSession):
        with self._session_lock:
            if self._active_session is session:
                self._active_session = None

    # ---- state / logs ----

    def state(self) -> dict:
        try:
            return dict(self.controller.get_state() or {})
        except Exception as e:  # noqa: BLE001
            raise BridgeError(f"读取状态失败: {e}") from e

    def logs(self, lines: int = 100) -> list[str]:
        try:
            return list(self.controller.get_logs(lines) or [])
        except Exception as e:  # noqa: BLE001
            self.logger.debug("读取日志失败: %s", e)
            return []

    def agent_status(self) -> dict:
        agent = self._agent
        llm = getattr(self.controller, "llm", None)
        llm_available = int(getattr(llm, "available_count", 0) or 0)
        info: dict[str, Any] = {
            "ready": agent is not None,
            "error": self._agent_error or None,
            "llm_available": llm_available,
            "conversation_id": getattr(agent, "conversation_id", None) if agent else None,
        }
        if agent is not None:
            try:
                info["summary"] = agent.summary()
            except Exception as e:  # noqa: BLE001
                info["summary"] = {"error": str(e)}
        return info

    # ---- conversations ----

    def _require_agent(self):
        try:
            return self.ensure_agent()
        except BridgeError:
            raise

    @staticmethod
    def _message_to_dto(message) -> dict:
        mtype = getattr(message, "type", "")
        content = getattr(message, "content", "")
        if not isinstance(content, str):
            content = str(content)
        if mtype == "human":
            return {"role": "user", "content": content}
        if mtype == "ai":
            calls = []
            for tc in getattr(message, "tool_calls", None) or []:
                calls.append({
                    "name": tc.get("name", ""),
                    "args": tc.get("args") or {},
                })
            return {"role": "assistant", "content": content, "tool_calls": calls}
        if mtype == "tool":
            return {
                "role": "tool",
                "name": getattr(message, "name", "") or "tool",
                "content": content,
            }
        return {"role": mtype or "system", "content": content}

    def list_conversations(self) -> list[dict]:
        agent = self._require_agent()
        try:
            return list(agent.list_conversations() or [])
        except Exception as e:  # noqa: BLE001
            raise BridgeError(f"读取历史失败: {e}") from e

    def open_conversation(self, conversation_id: str) -> dict:
        agent = self._require_agent()
        try:
            messages = agent.open_conversation(conversation_id)
        except KeyError as e:
            raise NotFoundError(str(e)) from e
        except Exception as e:  # noqa: BLE001
            raise BridgeError(f"打开会话失败: {e}") from e
        return {
            "conversation_id": conversation_id,
            "messages": [self._message_to_dto(m) for m in messages],
        }

    def new_conversation(self, save: bool = True) -> dict:
        agent = self._agent
        saved = None
        if save and agent is not None:
            try:
                saved = agent.save_conversation()
            except Exception as e:  # noqa: BLE001
                self.logger.debug("保存对话到知识库失败: %s", e)
        if agent is not None:
            try:
                agent.clear_conversation()
            except Exception as e:  # noqa: BLE001
                raise BridgeError(f"清空对话失败: {e}") from e
        return {
            "saved": saved,
            "conversation_id": getattr(agent, "conversation_id", None) if agent else None,
        }

    def save_conversation(self) -> Optional[str]:
        agent = self._agent
        if agent is None:
            return None
        try:
            return agent.save_conversation()
        except Exception as e:  # noqa: BLE001
            raise BridgeError(f"保存对话失败: {e}") from e

    # ---- chat ----

    def open_chat(self, message: str, ephemeral: bool = False) -> ChatSession:
        if self.busy:
            raise ChatBusyError("已有对话正在进行，请等待完成或取消")
        agent = self._require_agent()
        session = ChatSession(
            self, agent, message, ephemeral=ephemeral,
            timeout=self._approval_timeout,
        )
        with self._session_lock:
            if self._active_session is not None:
                raise ChatBusyError("已有对话正在进行，请等待完成或取消")
            self._active_session = session
        session.start()
        return session

    def submit_approval(self, request_id: str, decision: dict) -> bool:
        with self._session_lock:
            session = self._active_session
        if session is None:
            return False
        return session.submit_approval(request_id, decision)

    def cancel_chat(self) -> bool:
        with self._session_lock:
            session = self._active_session
        if session is None:
            return False
        session.cancel()
        return True

    # ---- quick actions ----

    def quick_stream(self, action: str) -> Generator[dict, None, None]:
        if action == "scan":
            yield {"type": "text", "content": quick_scan_report(self.controller)}
            yield {"type": "done", "ok": True, "conversation_id": None}
            return
        if action == "virus":
            yield {"type": "text", "content": virus_check_report(self.controller)}
            yield {"type": "done", "ok": True, "conversation_id": None}
            return
        if action == "vuln":
            yield {"type": "text", "content": vuln_check_report(self.controller)}
            yield {"type": "done", "ok": True, "conversation_id": None}
            return

        state = self.state()
        if action == "report":
            yield {"type": "text", "content": security_report_preface(state)}
            llm = getattr(self.controller, "llm", None)
            if int(getattr(llm, "available_count", 0) or 0) == 0:
                yield {"type": "done", "ok": True, "conversation_id": None}
                return
            try:
                agent = self._require_agent()
            except BridgeError as e:
                yield {"type": "error", "content": str(e)}
                yield {"type": "done", "ok": False, "conversation_id": None}
                return
            if int(getattr(getattr(agent, "llm", None), "available_count", 1) or 0) == 0:
                yield {"type": "text", "content": "未配置 AI 模型。"}
                yield {"type": "done", "ok": True, "conversation_id": None}
                return
            yield from self._quick_agent_events(SECURITY_REPORT_PROMPT)
            return

        if action == "fix":
            issues = collect_issues(state)
            if not issues:
                yield {"type": "text", "content": NO_ISSUES_ADVICE}
                yield {"type": "done", "ok": True, "conversation_id": None}
                return
            yield {"type": "text", "content": "发现以下问题：\n" +
                                              "\n".join(f"  - {i}" for i in issues)}
            llm = getattr(self.controller, "llm", None)
            if int(getattr(llm, "available_count", 0) or 0) == 0:
                yield {"type": "text", "content": local_fix_advice(state)}
                yield {"type": "done", "ok": True, "conversation_id": None}
                return
            try:
                agent = self._require_agent()
            except BridgeError as e:
                yield {"type": "error", "content": str(e)}
                yield {"type": "done", "ok": False, "conversation_id": None}
                return
            if int(getattr(getattr(agent, "llm", None), "available_count", 1) or 0) == 0:
                yield {"type": "text", "content": local_fix_advice(state)}
                yield {"type": "done", "ok": True, "conversation_id": None}
                return
            yield from self._quick_agent_events(fix_advice_prompt(issues))
            return

        yield {"type": "error", "content": f"Unknown quick action: {action}"}
        yield {"type": "done", "ok": False, "conversation_id": None}

    def _quick_agent_events(self, prompt: str) -> Generator[dict, None, None]:
        try:
            session = self.open_chat(prompt, ephemeral=True)
        except BridgeError as e:
            yield {"type": "error", "content": str(e)}
            yield {"type": "done", "ok": False, "conversation_id": None}
            return
        yield from session.events()


# ---- HTTP server ----

API_CATALOG: dict[str, Any] = {
    "name": "AI Security Guardian local API",
    "version": "1",
    "transport": "HTTP on 127.0.0.1; streaming endpoints return application/x-ndjson",
    "endpoints": [
        {"method": "GET", "path": "/api", "description": "This catalog"},
        {"method": "GET", "path": "/api/health", "description": "Liveness probe"},
        {"method": "GET", "path": "/api/state",
         "description": "Current GuardianController state snapshot"},
        {"method": "GET", "path": "/api/logs?lines=100",
         "description": "Tail guardian log lines"},
        {"method": "GET", "path": "/api/agent/status",
         "description": "Agent readiness, LLM availability, conversation id, summary"},
        {"method": "GET", "path": "/api/conversations",
         "description": "List archived conversations"},
        {"method": "POST", "path": "/api/conversations/open",
         "body": {"conversation_id": "string"},
         "description": "Switch to an archived conversation and return messages"},
        {"method": "POST", "path": "/api/conversations/new",
         "body": {"save": "boolean (default true)"},
         "description": "Optionally save current conversation to KB, then start a new thread"},
        {"method": "POST", "path": "/api/conversations/save",
         "description": "Save current conversation to the knowledge base"},
        {"method": "POST", "path": "/api/chat",
         "body": {"message": "string", "ephemeral": "boolean (default false)"},
         "description": "Stream one agent turn as NDJSON events"},
        {"method": "POST", "path": "/api/chat/approval",
         "body": {"request_id": "string", "approved": "boolean", "reason": "string"},
         "description": "Answer a pending approval_request (fail-closed: default deny)"},
        {"method": "POST", "path": "/api/chat/cancel",
         "description": "Cancel the active chat stream; pending approvals are denied"},
        {"method": "POST", "path": "/api/quick",
         "body": {"action": "scan|virus|vuln|report|fix"},
         "description": "Run a quick security report / agent task as NDJSON events"},
    ],
    "stream_event_types": {
        "text": "{type, content, delta?}",
        "agent_start": "{type, name, display_name, task}",
        "agent_end": "{type, name, display_name, summary, result}",
        "tool_start": "{type, name, arguments}",
        "tool_result": "{type, name, result}",
        "approval_request": "{type, request_id, payload}",
        "error": "{type, content}",
        "done": "{type, ok, cancelled, conversation_id}",
    },
}


class _GuardianHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, handler, bridge: GuardianBridge):
        self.bridge = bridge
        super().__init__(address, handler)


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: _GuardianHTTPServer

    def log_message(self, fmt, *args):  # noqa: A003 - stdlib API
        self.server.bridge.logger.debug("api %s - " + fmt, self.address_string(), *args)

    # ---- helpers ----

    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")

    def _send_json(self, status: int, payload: Any):
        body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._cors()
        self.end_headers()
        try:
            self.wfile.write(body)
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass
        self.close_connection = True

    def _read_json(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0:
            return {}
        if length > 1024 * 1024:
            raise ValueError("request body too large")
        raw = self.rfile.read(length)
        if not raw.strip():
            return {}
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("JSON body must be an object")
        return data

    def _stream_ndjson(self, events, on_disconnect=None):
        try:
            self.send_response(200)
            self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("Connection", "close")
            self._cors()
            self.end_headers()
        except (BrokenPipeError, ConnectionResetError):
            if on_disconnect:
                on_disconnect()
            return
        self.close_connection = True
        try:
            for event in events:
                line = json.dumps(event, ensure_ascii=False, default=str) + "\n"
                self.wfile.write(line.encode("utf-8"))
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            if on_disconnect:
                on_disconnect()
        except Exception as e:  # noqa: BLE001 - 流已开始，只能发 error 事件收尾
            self.server.bridge.logger.exception("stream failed: %s", e)
            try:
                line = json.dumps({"type": "error", "content": str(e)},
                                  ensure_ascii=False) + "\n"
                self.wfile.write(line.encode("utf-8"))
                self.wfile.flush()
            except OSError:
                pass

    def _bridge_error(self, e: Exception) -> int:
        if isinstance(e, ChatBusyError):
            self._send_json(409, {"error": "chat_busy", "detail": str(e)})
            return 409
        if isinstance(e, NotFoundError):
            self._send_json(404, {"error": "not_found", "detail": str(e)})
            return 404
        self._send_json(503, {"error": "bridge_error", "detail": str(e)})
        return 503

    # ---- routing ----

    def do_OPTIONS(self):  # noqa: N802
        self.send_response(204)
        self.send_header("Content-Length", "0")
        self._cors()
        self.end_headers()
        self.close_connection = True

    def do_GET(self):  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        bridge = self.server.bridge
        try:
            if path == "/api":
                self._send_json(200, API_CATALOG)
            elif path == "/api/health":
                self._send_json(200, {"ok": True})
            elif path == "/api/state":
                self._send_json(200, bridge.state())
            elif path == "/api/logs":
                qs = parse_qs(parsed.query)
                try:
                    lines = int((qs.get("lines") or ["100"])[0])
                except ValueError:
                    lines = 100
                lines = max(1, min(lines, 1000))
                self._send_json(200, {"lines": bridge.logs(lines)})
            elif path == "/api/agent/status":
                self._send_json(200, bridge.agent_status())
            elif path == "/api/conversations":
                self._send_json(200, {"conversations": bridge.list_conversations()})
            else:
                self._send_json(404, {"error": "not_found", "path": path})
        except BridgeError as e:
            self._bridge_error(e)
        except Exception as e:  # noqa: BLE001
            bridge.logger.exception("GET %s failed: %s", path, e)
            self._send_json(500, {"error": "internal_error", "detail": str(e)})

    def do_POST(self):  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        bridge = self.server.bridge
        try:
            body = self._read_json()
        except Exception as e:  # noqa: BLE001
            self._send_json(400, {"error": "bad_request", "detail": str(e)})
            return

        try:
            if path == "/api/chat":
                message = body.get("message")
                if not isinstance(message, str) or not message.strip():
                    self._send_json(400, {"error": "bad_request",
                                          "detail": "message must be a non-empty string"})
                    return
                try:
                    session = bridge.open_chat(
                        message, ephemeral=bool(body.get("ephemeral", False)))
                except ChatBusyError as e:
                    self._bridge_error(e)
                    return
                except BridgeError as e:
                    self._bridge_error(e)
                    return
                self._stream_ndjson(session.events(), on_disconnect=session.cancel)
            elif path == "/api/chat/approval":
                request_id = body.get("request_id")
                if not isinstance(request_id, str) or not request_id:
                    self._send_json(400, {"error": "bad_request",
                                          "detail": "request_id is required"})
                    return
                decision = {
                    "approved": bool(body.get("approved", False)),
                    "reason": str(body.get("reason") or
                                  ("gui_user" if body.get("approved") else "gui_denied")),
                }
                ok = bridge.submit_approval(request_id, decision)
                if ok:
                    self._send_json(200, {"ok": True})
                else:
                    self._send_json(404, {"error": "unknown_request"})
            elif path == "/api/chat/cancel":
                self._send_json(200, {"ok": bridge.cancel_chat()})
            elif path == "/api/quick":
                action = body.get("action")
                if action not in QUICK_ACTIONS:
                    self._send_json(400, {"error": "bad_request",
                                          "detail": f"action must be one of {list(QUICK_ACTIONS)}"})
                    return
                if action in AGENT_QUICK_ACTIONS and bridge.busy:
                    self._send_json(409, {"error": "chat_busy",
                                          "detail": "已有对话正在进行"})
                    return
                self._stream_ndjson(bridge.quick_stream(action),
                                    on_disconnect=bridge.cancel_chat)
            elif path == "/api/conversations/open":
                conversation_id = body.get("conversation_id")
                if not isinstance(conversation_id, str) or not conversation_id:
                    self._send_json(400, {"error": "bad_request",
                                          "detail": "conversation_id is required"})
                    return
                self._send_json(200, bridge.open_conversation(conversation_id))
            elif path == "/api/conversations/new":
                self._send_json(200, bridge.new_conversation(
                    save=bool(body.get("save", True))))
            elif path == "/api/conversations/save":
                self._send_json(200, {"saved": bridge.save_conversation()})
            else:
                self._send_json(404, {"error": "not_found", "path": path})
        except BridgeError as e:
            self._bridge_error(e)
        except Exception as e:  # noqa: BLE001
            bridge.logger.exception("POST %s failed: %s", path, e)
            self._send_json(500, {"error": "internal_error", "detail": str(e)})


class GuardianAPIServer:
    """Start/stop a local Guardian HTTP API server."""

    def __init__(self, bridge: GuardianBridge, host: str = "127.0.0.1", port: int = 0):
        self.bridge = bridge
        self.host = host
        self.port = int(port)
        self._httpd: Optional[_GuardianHTTPServer] = None
        self._thread: Optional[threading.Thread] = None

    def _ensure_httpd(self):
        if self._httpd is None:
            self._httpd = _GuardianHTTPServer(
                (self.host, self.port), _Handler, self.bridge)
            self.port = self._httpd.server_address[1]
        return self._httpd

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def start(self) -> "GuardianAPIServer":
        httpd = self._ensure_httpd()
        self._thread = threading.Thread(
            target=httpd.serve_forever, name="GuardianAPIServer", daemon=True)
        self._thread.start()
        logger.info("Guardian API listening on %s", self.url)
        return self

    def serve_forever(self):
        httpd = self._ensure_httpd()
        logger.info("Guardian API listening on %s", self.url)
        httpd.serve_forever()

    def stop(self):
        httpd = self._httpd
        if httpd is None:
            return
        self._httpd = None
        try:
            httpd.shutdown()
        except Exception:  # noqa: BLE001
            pass
        try:
            httpd.server_close()
        except Exception:  # noqa: BLE001
            pass
        if self._thread is not None:
            self._thread.join(timeout=2)
            self._thread = None
