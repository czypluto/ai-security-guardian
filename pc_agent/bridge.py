"""Bridge layer — UI ↔ GuardianController / AgentCore 业务编排。

包含：
  * 业务错误类型（BridgeError / ChatBusyError / NotFoundError）；
  * ChatSession：驱动 AgentCore.run_stream，并在审批点通过队列与事件握手；
  * GuardianBridge：生命周期、会话历史、快捷报告、模型设置热重载。

不依赖 HTTP 层：api_server.py 只负责协议解析与路由，便于替换传输层/单测。
"""
from __future__ import annotations

import logging
import queue
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Generator, Optional

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from pc_agent.llm_settings import LLMSettingsStore  # noqa: E402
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

logger = logging.getLogger("Guardian.Bridge")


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

    def _report_activity(self, status: str, task: str = ''):
        controller = self.bridge.controller
        fn = getattr(controller, "set_ai_activity", None)
        if callable(fn):
            try:
                fn(status, task)
            except Exception:  # noqa: BLE001 - 状态上报失败不影响对话
                pass

    def _run(self):
        had_error = False
        self._report_activity("working", f"对话: {self.message[:40]}")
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
            self._report_activity("idle", "")


# ---- Bridge ----

class GuardianBridge:
    """把 GuardianController + AgentCore 包装成 UI/Agent 可消费的稳定接口。"""

    def __init__(self, controller, logger: Optional[logging.Logger] = None,
                 config_path: Optional[str] = None, agent=None,
                 agent_factory=None, approval_timeout: Optional[float] = None,
                 env_path: Optional[str] = None):
        self.controller = controller
        self.logger = logger or logging.getLogger("Guardian.Bridge")
        self.config_path = Path(config_path) if config_path else Path(__file__).parent / "config.yaml"
        self.env_path = Path(env_path) if env_path else _ROOT / ".env"
        self.llm_settings_store = LLMSettingsStore(self.config_path, self.env_path)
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

        cfg = AgentConfig.from_config_file(str(self.config_path))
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

    # ---- LLM settings ----

    def llm_settings(self) -> dict:
        controller_llm = getattr(self.controller, "llm", None)
        llm_available = int(getattr(controller_llm, "available_count", 0) or 0)
        return {
            "providers": self.llm_settings_store.snapshot(),
            "llm_available": llm_available,
        }

    def save_llm_settings(self, provider: str, api_key: str,
                          model: Optional[str] = None,
                          base_url: Optional[str] = None,
                          max_tokens=None, temperature=None,
                          timeout=None) -> dict:
        """Persist API key + provider params, then hot-reload the LLM client."""
        if self.busy:
            raise ChatBusyError("对话进行中，无法修改模型配置")
        providers = self.llm_settings_store.save(
            provider, api_key, model=model, base_url=base_url,
            max_tokens=max_tokens, temperature=temperature, timeout=timeout,
        )

        reload_fn = getattr(self.controller, "reload_llm", None)
        if callable(reload_fn):
            try:
                reload_fn()
            except Exception as e:  # noqa: BLE001
                self.logger.warning("热重载 LLM 失败: %s", e)

        # 丢弃旧 AgentCore，下一次对话使用新配置重建
        with self._agent_lock:
            self._agent = None
            self._agent_error = ""
            self._warmup_started = False

        result = self.llm_settings()
        result["providers"] = providers
        result["ok"] = True
        return result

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

    def delete_conversation(self, conversation_id: str) -> dict:
        """永久删除一个历史会话（索引 + transcript）。"""
        if self.busy:
            raise ChatBusyError("对话进行中，无法删除会话")
        agent = self._require_agent()
        deleter = getattr(agent, "delete_conversation", None)
        if not callable(deleter):
            raise BridgeError("当前 Agent 不支持删除会话")
        try:
            removed = deleter(conversation_id)
        except (KeyError, ValueError) as e:
            raise NotFoundError(str(e)) from e
        except Exception as e:  # noqa: BLE001
            raise BridgeError(f"删除会话失败: {e}") from e
        if not removed:
            raise NotFoundError(f"未知会话: {conversation_id}")
        return {"deleted": True, "conversation_id": conversation_id}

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
