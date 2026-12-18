"""Agent Core —— 基于 LangGraph 状态图的多智能体编排。

这里是「总控 (supervisor) + 专门子智能体」的装配层。``AgentCore`` 是
「装配 + 翻译」的薄壳：

  * **装配**：LLMRouter / ToolRegistry / MCP / Skills / KB -> 一张编译好的多智能体图
    （子智能体分工见 ``agent/subagents.py``）
  * **翻译**：把图产出的 custom 事件原样吐出；遇到 ``interrupt()`` 就交给
    调用方去问人，然后用 ``Command(resume=...)`` 续跑

对外契约（``run`` / ``run_stream`` / ``save_conversation`` / ``clear_conversation``
/ ``summary``）保持稳定，桌面端通过本地 API 调用同一套实现。

顺带修掉的两个旧问题：
  * 「本轮命中哪个技能」现在是**每轮 state**，不是常驻实例属性 —— 旧实现里
    消费者提前跳出生成器或抛异常时 ``_active_skill`` 会永久残留，之后每轮都注入
    同一个技能；这在结构上不可能再发生了。
  * 对话历史由 checkpointer 按 ``thread_id`` 承载，而不是每轮重建
    ``[system, user]`` —— LLM 现在真的能看到上文。
"""
from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Generator, Optional

from langchain_core.messages import BaseMessage, HumanMessage
from langgraph.errors import GraphRecursionError
from langgraph.types import Command

from .config import AgentConfig
from .conversations import ConversationIndex, title_from_messages
from .graph import build_graph, build_system_prompt, extract_interrupts, recursion_limit_for
from .graph_model import LLMUnavailableError, build_chat_model
from .llm import LLMRouter
from .mcp_client import MCPManager
from .skill_loader import Skill, SkillManager
from .subagents import resolve_subagents
from .tool_registry import ToolDef, ToolRegistry
from .tools import create_tool_registry
from .transcript import TranscriptStore

if TYPE_CHECKING:
    from .knowledge_base import KnowledgeBase

logger = logging.getLogger("Guardian.Agent")


class AgentCore:
    """多智能体 security agent（由 LangGraph 状态图驱动）。

    装配关系::

        LLM Router（多 provider 故障转移）
          |
        Tool Registry（内置 + MCP 发现 + 技能）
          |
        agent/graph.py 的多智能体状态图
          +-- supervisor  总控：决定委派给哪个子智能体 / 汇总终局
          +-- dispatch    把 delegate_to_* 调用转成子智能体任务
          +-- <subagent>  各自领域 ReAct 循环（只绑定自己的工具）
          +-- approval    interrupt() 等人工批准（仅敏感工具）
          +-- tools       执行（永不重放，副作用恰好一次）
          +-- finish_subagent  子智能体报告回填总控
    """

    def __init__(self, config: AgentConfig, tool_registry: ToolRegistry = None,
                 knowledge_base: "KnowledgeBase" = None):
        self.config = config
        self.llm = LLMRouter(config.providers)
        self.tools = tool_registry or create_tool_registry()
        self._conversation_id: Optional[str] = None
        self.transcripts = TranscriptStore(config.transcript_dir or None)
        self.conversations = ConversationIndex(config.conversation_index_dir or None)

        # Knowledge base (optional)
        self.kb = knowledge_base
        self._kb_enabled = config.knowledge_base_enabled and self.kb is not None
        self._kb_top_k = config.knowledge_base_top_k

        # MCP: connect to external MCP servers
        self.mcp = MCPManager()
        self.mcp.add_servers_from_config(config.mcp_servers)
        self._merge_mcp_tools()

        # Skills: auto-load from skills/ directories
        self.skills = SkillManager(config.skill_dirs)
        self.skills.load_all()
        # 兼容保留的旧属性名（summary 会读）；真正的「本轮技能」
        # 在图的 state 里，见 graph.GuardianState.active_skill
        self._active_skill: Optional[Skill] = None
        self._last_active_skill: Optional[str] = None

        # Conversation tracking for KB save
        self._conversation_messages: list[dict] = []

        # 图与 thread：thread_id 决定 checkpoint 的归属，clear 时换一个新 thread
        self._thread_id: str = ""
        self._graph_config: dict = {}
        # 审批回调：由驱动方（GUI 的 worker）临时挂上。为空时走 CLI 的 input()。
        self.approval_callback = None
        self._register_history_tool()
        self._model = build_chat_model(self.llm, config)
        self._graph = build_graph(
            config, self.tools, self._model, skills=self.skills, kb=self.kb,
        )
        self._new_thread()

    # ---- MCP & Skills integration ----

    def _merge_mcp_tools(self):
        """Register MCP-discovered tools into the built-in registry."""

        def _make_handler(tool_name: str):
            # ToolDef.execute 用 handler(**arguments) 展开模型返回的 dict，
            # 所以这里必须收 **kwargs。若写成 handler(args)，
            # {"query": "x"} 会被展开成 query="x"，直接 TypeError。
            def handler(**kwargs):
                return self._mcp_tool_handler(tool_name, kwargs)
            return handler

        for mcp_tool in self.mcp.get_all_tools():
            self.tools.register(ToolDef(
                name=mcp_tool.name,
                description=mcp_tool.description,
                parameters=mcp_tool.input_schema.get("properties", {}),
                handler=_make_handler(mcp_tool.name),
                # 外部 MCP server 可执行任意代码 —— 标注为最高风险等级。
                # 但 requires_approval 保持默认 False：审批名单锁定在内置工具上
                # （见 tool 定义处的 APPROVAL_REQUIRED_TOOLS），MCP 工具靠
                # installer 的安装前扫描 + 用户手工 review 把关。
                risk_level="dangerous",
            ))
        mc = self.mcp.total_tools
        if mc:
            logger.info(f"MCP: {mc} external tools merged (servers: {self.mcp.connected_servers})")

    def _mcp_tool_handler(self, tool_name: str, arguments: dict) -> dict:
        """Handler for MCP tools — routed through MCP client."""
        result_json, server = self.mcp.call_tool(tool_name, arguments)
        try:
            return json.loads(result_json)
        except json.JSONDecodeError:
            return {"result": result_json}

    def _build_system_prompt(self, kb_context: str = "") -> str:
        """兼容保留 —— 实际拼装在 graph 的 supervisor 节点里（同一份实现）。"""
        return build_system_prompt(
            self.config, self.skills,
            {"kb_context": kb_context, "active_skill": None},
            subagents=self.subagents,
        )

    # ---- 历史回查工具 ----

    def _register_history_tool(self):
        """注册 query_history —— 只读当前会话的长期副本，不需要审批。"""
        self.tools.register(ToolDef(
            name="query_history",
            description="Search the current conversation's archived history. "
                        "Use this when you need details from earlier turns that "
                        "have been compressed out of the short-term context. "
                        "Returns turn_id, timestamp, snippet and score.",
            parameters={
                "query": {
                    "type": "string",
                    "description": "What to look for in earlier turns",
                    "required": True,
                },
                "limit": {
                    "type": "integer",
                    "description": "Maximum number of turns to return (default 5)",
                    "default": 5,
                },
            },
            handler=self._query_history,
        ))

    def _query_history(self, query: str, limit: int = 5) -> dict:
        if not self._conversation_id:
            return {"error": "当前没有活动会话"}
        try:
            return {
                "conversation_id": self._conversation_id,
                "results": self.transcripts.search(
                    self._conversation_id, query, int(limit or 5)),
            }
        except Exception as e:  # noqa: BLE001 - 回查失败不影响主流程
            logger.warning("query_history 失败: %s", e)
            return {"error": str(e)}

    # ---- 图 / thread ----

    def _new_conversation_id(self) -> str:
        return f"conv-{datetime.now():%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:6]}"

    def _new_thread(self) -> str:
        """开一段新对话：conversation_id 与 thread_id 都由它派生。

        thread_id 不再随机生成，而是稳定映射到 conversation_id，
        这样重启/打开历史会话时还能找回同一个 checkpoint。
        """
        self._conversation_id = self._new_conversation_id()
        self._thread_id = f"guardian-{self._conversation_id}"
        self._graph_config = {
            "configurable": {"thread_id": self._thread_id},
            "recursion_limit": recursion_limit_for(self.config),
        }
        return self._thread_id

    # ---- Public API ----

    def run(self, user_input: str) -> str:
        """Run agent, return final text."""
        result_parts: list[str] = []
        for event in self.run_stream(user_input):
            if event["type"] == "text":
                result_parts.append(event["content"])
            elif event["type"] == "error":
                result_parts.append(f"\n[Error: {event['content']}]\n")
        return "".join(result_parts)

    def run_stream(self, user_input: str,
                   ephemeral: bool = False) -> Generator[dict, None, None]:
        """跑一轮，产出 `{type: text|tool_start|tool_result|error}` 事件。

        事件格式与改造前完全一致，桌面端通过 NDJSON 透传这些事件。

        中断控制流：`graph.stream` 遇到 `interrupt()` 时本次迭代就结束了，
        于是在这里问用户，再用 `Command(resume=...)` **新开一次** stream。
        恢复不是「继续同一个生成器」，而是「用新输入再跑一次」。

        `ephemeral=True` 用于 GUI 的「生成安全报告 / 修复建议」这类一次性任务：
        走一个临时 thread，既不污染用户的对话历史，也不写进 KB 落库的消息里。
        """
        graph_config = self._graph_config
        turn_id = f"t-{datetime.now():%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:6]}"
        conversation_id = self._conversation_id or ""
        if ephemeral:
            conversation_id = f"ephemeral-{uuid.uuid4().hex}"
            graph_config = {
                **self._graph_config,
                "configurable": {"thread_id": conversation_id},
            }
        else:
            self._conversation_messages.append({"role": "user", "content": user_input})

        payload = {
            "messages": [HumanMessage(content=user_input)],
            "user_input": user_input,
            "turn_id": turn_id,
            "conversation_id": conversation_id,
        }

        try:
            while True:
                interrupts = []
                for part in self._graph.stream(
                    payload, graph_config,
                    stream_mode=["updates", "custom"], version="v2",
                ):
                    if part["type"] == "custom":
                        # 节点已按旧格式产出事件，直通即可
                        yield part["data"]
                    elif part["type"] == "updates":
                        interrupts.extend(extract_interrupts(part["data"]))

                if not interrupts:
                    break

                decisions = [self._ask_approval(item.value) for item in interrupts]
                # 通常一次只有一个（图会在第一个未恢复的中断处停下）
                payload = Command(resume=decisions[0] if len(decisions) == 1 else decisions)

        except LLMUnavailableError as e:
            yield {"type": "error", "content": str(e)}
            return
        except GraphRecursionError:
            # 兜底：语义上限（agent 节点里的 iteration 判断）本该先触发
            logger.warning("图触及 recursion_limit，按最大迭代截断")
            yield {"type": "text", "content": "[Max iterations reached]"}
            return

        if not ephemeral:
            self._archive_turn(turn_id)
            self._record_result(graph_config)

    def _archive_turn(self, turn_id: str):
        """把本轮消息追加到长期副本（turn 级 JSONL）。"""
        if not self._conversation_id:
            return
        try:
            values = self._graph.get_state(self._graph_config).values or {}
            messages = values.get("messages") or []
            start = 0
            for i in range(len(messages) - 1, -1, -1):
                if isinstance(messages[i], HumanMessage):
                    start = i
                    break
            turn_messages = messages[start:]
            if turn_messages:
                appended = self.transcripts.append_turn(
                    self._conversation_id, turn_id, turn_messages)
                if appended:
                    title = title_from_messages(turn_messages)
                    if self.conversations.get(self._conversation_id) is None:
                        self.conversations.create(
                            self._conversation_id, self._thread_id,
                            title=title,
                            transcript_path=self.transcripts.path_for(
                                self._conversation_id),
                        )
                    self.conversations.record_turn(
                        self._conversation_id, len(turn_messages), title=title)
        except Exception as e:  # noqa: BLE001 - 归档失败不该让本轮报错
            logger.warning("归档 turn 失败: %s", e)

    # ---- 会话历史 ----

    def _sync_conversation_index(self):
        """把没有索引条目的 transcript 补进来（兼容旧数据/手工拷贝）。"""
        for conversation_id in self.transcripts.list_conversation_ids():
            if self.conversations.get(conversation_id) is not None:
                continue
            try:
                messages = self.transcripts.load_messages(conversation_id)
            except Exception:
                continue
            title = title_from_messages(messages)
            self.conversations.create(
                conversation_id, f"guardian-{conversation_id}",
                title=title,
                transcript_path=self.transcripts.path_for(conversation_id),
            )
            self.conversations.update(
                conversation_id, message_count=len(messages), title=title)

    def list_conversations(self) -> list[dict]:
        """按更新时间倒序列出历史会话（只读索引，不加载全文）。"""
        self._sync_conversation_index()
        return [meta.to_dict() for meta in self.conversations.list()]

    def open_conversation(self, conversation_id: str) -> list[BaseMessage]:
        """切换到历史会话并返回完整消息（供 UI 展示）。

        - 模型状态优先用该 thread 的 checkpoint；
        - checkpoint 不存在时，用 transcript 重建 state；
        - UI 展示始终以 transcript 为准。
        """
        self._sync_conversation_index()
        meta = self.conversations.get(conversation_id)
        if meta is None:
            raise KeyError(f"未知会话: {conversation_id}")

        messages = self.transcripts.load_messages(conversation_id)
        self._conversation_id = conversation_id
        self._thread_id = meta.thread_id or f"guardian-{conversation_id}"
        self._graph_config = {
            "configurable": {"thread_id": self._thread_id},
            "recursion_limit": recursion_limit_for(self.config),
        }

        try:
            values = self._graph.get_state(self._graph_config).values or {}
        except Exception as e:  # noqa: BLE001
            logger.warning("读取会话 checkpoint 失败(%s)", e)
            values = {}

        if not values.get("messages") and messages:
            # 没有可用 checkpoint：用 transcript 重建一个，保证续聊能接上
            try:
                self._graph.update_state(self._graph_config, {
                    "messages": messages,
                    "conversation_id": conversation_id,
                    "summary": "",
                    "compressed_through_index": 0,
                    "turn_id": "",
                })
            except Exception as e:  # noqa: BLE001
                logger.warning("重建会话 state 失败(%s)", e)

        # 供 KB 保存/横幅使用
        self._conversation_messages = [
            {"role": "user" if m.type == "human" else "assistant",
             "content": m.content if isinstance(m.content, str) else str(m.content)}
            for m in messages
            if m.type in ("human", "ai")
        ]
        return messages

    def delete_conversation(self, conversation_id: str) -> bool:
        """永久删除一个历史会话（索引 + transcript + 当前线程重置）。"""
        meta = self.conversations.get(conversation_id)
        try:
            removed_transcript = self.transcripts.delete(conversation_id)
        except ValueError as e:
            raise KeyError(str(e)) from e
        removed_index = self.conversations.delete(conversation_id)
        if not (removed_transcript or removed_index):
            raise KeyError(f"未知会话: {conversation_id}")

        if conversation_id == self._conversation_id:
            self.clear_conversation()

        thread_id = meta.thread_id if meta else f"guardian-{conversation_id}"
        try:
            checkpointer = getattr(self._graph, "checkpointer", None)
            deleter = getattr(checkpointer, "delete_thread", None)
            if callable(deleter):
                deleter(thread_id)
        except Exception as e:  # noqa: BLE001 - checkpoint 清理失败不影响删除结果
            logger.debug("删除 checkpoint 失败(%s)", e)
        return True

    @property
    def conversation_id(self) -> Optional[str]:
        return self._conversation_id

    def _ask_approval(self, payload: dict) -> dict:
        """向用户征求一次执行批准。

        GUI 会在运行期间临时挂上 ``approval_callback``（由 worker 弹对话框），
        这里优先走它；否则退回终端交互，供 CLI 使用。
        """
        if self.approval_callback is not None:
            return self.approval_callback(payload)

        tool = payload.get("tool", "?")
        args = json.dumps(payload.get("arguments") or {}, ensure_ascii=False)
        risk = payload.get("risk_level", "unknown")

        print(f"\n  \033[33m[需确认]\033[0m {payload.get('message', f'是否允许执行 {tool}?')}"
              f"  \033[90m(风险等级: {risk})\033[0m")
        print(f"  \033[90m工具: {tool}\033[0m")
        print(f"  \033[90m参数: {args[:200]}\033[0m")
        try:
            answer = input("  \033[33m允许执行? (y/N): \033[0m").strip().lower()
        except (EOFError, KeyboardInterrupt):
            answer = "n"   # 无交互输入时 fail-closed

        approved = answer in ("y", "yes")
        return {"approved": approved, "reason": "cli_user" if approved else "cli_denied"}

    def _record_result(self, graph_config: dict = None):
        """一轮结束后把结果回写：KB 落库用的消息 + banner 展示用的技能名。"""
        try:
            values = self._graph.get_state(graph_config or self._graph_config).values or {}
        except Exception as e:  # noqa: BLE001 - 只是记录，失败不该让整轮报错
            logger.debug("读取图状态失败: %s", e)
            return

        final_text = values.get("final_text") or ""
        if final_text:
            self._conversation_messages.append(
                {"role": "assistant", "content": final_text})

        self._last_active_skill = values.get("active_skill")
        # 不在轮次之间残留（旧实现正是这里漏了清理才导致技能粘滞）
        self._active_skill = None

    # ---- Knowledge Base ----

    def save_conversation(self, metadata: dict = None) -> Optional[str]:
        """Save current conversation to knowledge base."""
        if not self._conversation_messages:
            return None
        if not self._kb_enabled or self.kb is None:
            return None
        try:
            conv_id = self.kb.add_conversation(self._conversation_messages, metadata)
            logger.info(f"对话已保存到知识库: {conv_id}")
            return conv_id
        except Exception as e:
            logger.warning(f"保存对话失败: {e}")
            return None

    def clear_conversation(self):
        """Clear conversation history (but keep KB)."""
        self._conversation_messages.clear()
        self._active_skill = None
        self._last_active_skill = None
        # 换 thread：旧 checkpoint 成为孤儿，历史不会再进新对话
        self._new_thread()

    # ---- Info ----

    @property
    def active_model(self) -> str:
        p = self.llm.active_provider
        return f"{p.name}/{p.model}" if p else "none"

    @property
    def tool_count(self) -> int:
        return len(self.tools.list_all())

    @property
    def skill_count(self) -> int:
        return len(self.skills.list_all())

    @property
    def subagents(self):
        """按当前工具注册表解析出的子智能体列表（含动态 MCP 工具组）。"""
        return resolve_subagents(self.tools)

    def summary(self) -> dict:
        subagents = self.subagents
        result = {
            "model": self.active_model,
            "builtin_tools": len(self.tools.list_all()) - self.mcp.total_tools,
            "mcp_tools": self.mcp.total_tools,
            "mcp_servers": self.mcp.connected_servers,
            "skills": len(self.skills.list_all()),
            "skills_active": self._last_active_skill,
            "kb_chunks": self.kb.get_stats()["bm25_chunks"] if self.kb else 0,
            "kb_convs": self.kb.conversation_count if self.kb else 0,
            "subagents": len(subagents),
            "subagent_names": [sa.name for sa in subagents],
        }
        return result
