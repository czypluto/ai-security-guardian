"""HTTP + NDJSON transport layer for the desktop UI.

只负责协议层：路由、JSON 编解码、CORS、NDJSON 流、错误码映射。
业务逻辑在 ``pc_agent/bridge.py``（会话/Agent/审批）与
``pc_agent/llm_settings.py``（模型配置持久化）中，与 HTTP 解耦。
"""
from __future__ import annotations

import json
import logging
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional
from urllib.parse import parse_qs, urlparse

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

# 再导出，保持既有导入路径 `from pc_agent.api_server import GuardianBridge, ...` 可用
from pc_agent.bridge import (  # noqa: E402,F401
    BridgeError,
    ChatBusyError,
    GuardianBridge,
    NotFoundError,
)

logger = logging.getLogger("Guardian.API")

QUICK_ACTIONS = ("scan", "virus", "vuln", "report", "fix")
AGENT_QUICK_ACTIONS = ("report", "fix")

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
        {"method": "GET", "path": "/api/settings/llm",
         "description": "LLM provider list and masked configuration status"},
        {"method": "POST", "path": "/api/settings/llm",
         "body": {"provider": "deepseek|custom", "api_key": "string",
                  "model": "string", "base_url": "string (custom required)",
                  "max_tokens": "integer (custom, default 1024)",
                  "temperature": "number 0-2 (custom, default 0.7)",
                  "timeout": "integer seconds (custom, default 30)"},
         "description": "Save API key/endpoint to .env + config.yaml and hot-reload LLM"},
        {"method": "GET", "path": "/api/conversations",
         "description": "List archived conversations"},
        {"method": "POST", "path": "/api/conversations/open",
         "body": {"conversation_id": "string"},
         "description": "Switch to an archived conversation and return messages"},
        {"method": "POST", "path": "/api/conversations/delete",
         "body": {"conversation_id": "string"},
         "description": "Permanently delete an archived conversation (index + transcript)"},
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
            elif path == "/api/settings/llm":
                self._send_json(200, bridge.llm_settings())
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
            elif path == "/api/settings/llm":
                try:
                    result = bridge.save_llm_settings(
                        provider=body.get("provider", ""),
                        api_key=body.get("api_key", ""),
                        model=body.get("model"),
                        base_url=body.get("base_url"),
                        max_tokens=body.get("max_tokens"),
                        temperature=body.get("temperature"),
                        timeout=body.get("timeout"),
                    )
                except ValueError as e:
                    self._send_json(400, {"error": "bad_request", "detail": str(e)})
                    return
                except ChatBusyError as e:
                    self._bridge_error(e)
                    return
                self._send_json(200, result)
            elif path == "/api/conversations/open":
                conversation_id = body.get("conversation_id")
                if not isinstance(conversation_id, str) or not conversation_id:
                    self._send_json(400, {"error": "bad_request",
                                          "detail": "conversation_id is required"})
                    return
                self._send_json(200, bridge.open_conversation(conversation_id))
            elif path == "/api/conversations/delete":
                conversation_id = body.get("conversation_id")
                if not isinstance(conversation_id, str) or not conversation_id:
                    self._send_json(400, {"error": "bad_request",
                                          "detail": "conversation_id is required"})
                    return
                self._send_json(200, bridge.delete_conversation(conversation_id))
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
