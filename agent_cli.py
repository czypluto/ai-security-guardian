#!/usr/bin/env python3
"""
AI Security Guardian — CLI Agent Interface

Usage:
  python agent_cli.py "scan my network for threats"
  python agent_cli.py --chat          Interactive chat mode
  python agent_cli.py --skill full-audit
  python agent_cli.py --list-tools    List available tools

Dify is the DESIGN platform — you prototype prompts and workflows there.
This CLI is the RUNTIME — the guardian agent that executes.
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

# Ensure pc_agent is importable for config loading
sys.path.insert(0, str(Path(__file__).parent / "pc_agent"))

from agent.config import AgentConfig
from agent.core import AgentCore
from agent.graph import resolve_approval_mode
from agent.knowledge_base import get_knowledge_base
from agent.tools import create_tool_registry


def make_console_safe():
    """让控制台输出永不因编码而崩。

    中文 Windows 的控制台默认 GBK，本程序到处是 emoji（🛡️ 等），
    一 print 就 UnicodeEncodeError —— 连 `--help` 都跑不完。
    这里把 stdout/stderr 兜底成 UTF-8 且不可编码字符替换而非抛异常。
    必须在 argparse 打印帮助**之前**调用，所以放在 main() 最前面。
    """
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name, None)
        if stream is None or not hasattr(stream, "reconfigure"):
            continue
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001 - 退一步：保留原编码，只保证不抛
            try:
                stream.reconfigure(errors="replace")
            except Exception:  # noqa: BLE001
                pass


def setup_logging():
    logging.basicConfig(
        level=logging.WARNING,
        format="%(message)s",
        stream=sys.stderr,
    )


def print_banner(agent: AgentCore):
    """Print startup banner."""
    s = agent.summary()
    print()
    print("  \033[1;36m🛡️  AI 网络安全管家\033[0m")
    print("  \033[90m─────────────────────────────────────────\033[0m")
    print(f"  Model:       \033[33m{s['model']}\033[0m")
    print(f"  Tools:       \033[33m{s['builtin_tools']} builtin\033[0m", end="")
    if s['mcp_tools']:
        print(f" + \033[35m{s['mcp_tools']} MCP\033[0m", end="")
    print()
    print(f"  MCP Servers: \033[35m{s['mcp_servers']}\033[0m")
    print(f"  Sub-agents:  \033[35m{s.get('subagents', 0)} specialized\033[0m")
    print(f"  Skills:      \033[36m{s['skills']} loaded\033[0m")
    if s.get('kb_chunks', 0) > 0:
        print(f"  Knowledge:   \033[35m{s['kb_chunks']} BM25 chunks, {s.get('kb_convs', 0)} convs\033[0m")
    print("  \033[90m─────────────────────────────────────────\033[0m")
    print()


def _print_tool(tool):
    desc = tool.description[:80]
    print(f"  \033[36m{tool.name}\033[0m")
    print(f"    {desc}")
    if tool.parameters:
        for pname, pinfo in tool.parameters.items():
            req = " (required)" if pinfo.get("required") else ""
            print(f"    - {pname}: {pinfo.get('type', 'any')}{req}")
    print()


def print_tools(agent: AgentCore):
    """Print available tools grouped by the sub-agent that owns them."""
    print()
    print("  \033[1mAvailable Tools (by sub-agent):\033[0m")
    print()
    shown = set()
    for sa in agent.subagents:
        print(f"  \033[1;35m[{sa.display_name}]\033[0m \033[90m({sa.name})\033[0m")
        print(f"    \033[90m{sa.description[:100]}\033[0m")
        print()
        for tool_name in sa.tools:
            tool = agent.tools.get(tool_name)
            if tool is not None and tool_name not in shown:
                _print_tool(tool)
                shown.add(tool_name)
    for tool in agent.tools.list_all():
        if tool.name not in shown:
            _print_tool(tool)
            shown.add(tool.name)


# ---- Stream display helpers ----

COLORS = {
    "tool_start": "\033[90m",   # gray
    "tool_result": "\033[90m",
    "agent_start": "\033[35m",  # magenta
    "agent_end": "\033[36m",    # cyan
    "text": "\033[0m",          # normal
    "error": "\033[31m",       # red
    "reset": "\033[0m",
}


def display_stream(events):
    """Consume streaming events and print formatted output."""
    for event in events:
        etype = event.get("type", "")
        color = COLORS.get(etype, "")

        if etype == "agent_start":
            name = event.get("display_name") or event.get("name", "?")
            task = str(event.get("task", "")).replace("\n", " ")
            print(f"  {color}[agent] {name} ← {task[:120]}\033[0m")

        elif etype == "agent_end":
            name = event.get("display_name") or event.get("name", "?")
            summary = str(event.get("summary") or event.get("result", "")).replace("\n", " ")
            print(f"  {color}[agent] {name} ✓ {summary[:200]}\033[0m")

        elif etype == "tool_start":
            name = event.get("name", "?")
            args = event.get("arguments", {})
            args_str = ", ".join(f"{k}={v}" for k, v in args.items()) if args else ""
            print(f"  {color}[tool] {name}({args_str})\033[0m")

        elif etype == "tool_result":
            result = event.get("result", "")
            try:
                parsed = __import__("json").loads(result)
                # Truncate for display
                if isinstance(parsed, dict):
                    summary = {k: v for k, v in list(parsed.items())[:5]}
                    display = __import__("json").dumps(summary, ensure_ascii=False, indent=2)
                    if len(parsed) > 5:
                        display += f"\n  ... ({len(parsed)} keys total)"
                    print(f"  {color}→ {display}\033[0m")
                else:
                    print(f"  {color}→ {str(parsed)[:200]}\033[0m")
            except Exception:
                print(f"  {color}→ {str(result)[:200]}\033[0m")

        elif etype == "text":
            sys.stdout.write(f"{color}{event['content']}\033[0m")
            sys.stdout.flush()

        elif etype == "error":
            print(f"\n  {color}[Error] {event['content']}\033[0m")

    print()


# ---- Helpers ----

def _confirm_and_save(agent: AgentCore) -> bool:
    """询问用户是否保存对话到知识库。返回 True 表示已保存。"""
    if not agent._conversation_messages:
        return False
    # 过滤出有效的 Q&A
    savable = [m for m in agent._conversation_messages
               if m.get("role") in ("user", "assistant")]
    if len(savable) < 2:
        return False

    try:
        answer = input("  \033[33m保存对话到知识库? (Y/n): \033[0m").strip().lower()
    except (EOFError, KeyboardInterrupt):
        answer = 'n'
    if answer not in ('', 'y', 'yes'):
        return False

    conv_id = agent.save_conversation()
    if conv_id:
        print(f"  \033[32m已保存: {conv_id}\033[0m")
        return True
    return False


# ---- Modes ----

def run_single_query(agent: AgentCore, query: str):
    """Run a single question and exit."""
    display_stream(agent.run_stream(query))


def run_chat_mode(agent: AgentCore):
    """Interactive chat REPL."""
    print_banner(agent)
    print("  Type \033[33m/help\033[0m for commands, \033[33m/quit\033[0m to exit.")
    print("  Type natural language, or \033[33m/run &lt;tool&gt;\033[0m to call a tool directly.")
    print()

    while True:
        try:
            user_input = input("  \033[36mYou>\033[0m ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            _confirm_and_save(agent)
            print("  Goodbye!")
            break

        if not user_input:
            continue

        # Slash commands
        if user_input.startswith("/"):
            parts = user_input[1:].split()
            cmd = ([parts[0].lower()] + parts[1:]) if parts else []
            if not cmd:
                continue
            if cmd[0] in ("q", "quit", "exit"):
                _confirm_and_save(agent)
                print("  Goodbye!")
                break
            elif cmd[0] == "help":
                print()
                print("  \033[1mCommands:\033[0m")
                print("  /help       Show this help")
                print("  /tools      List available tools")
                print("  /model      Show active model")
                print("  /clear      Clear conversation history (auto-saves)")
                print("  /save       Manually save conversation to KB")
                print("  /kb         Show knowledge base stats")
                print("  /history    List archived conversations")
                print("  /open ID    Open an archived conversation")
                print("  /quit       Exit")
                print()
            elif cmd[0] == "tools":
                print_tools(agent)
            elif cmd[0] == "model":
                print(f"  Active model: {agent.active_model}")
                print(f"  Tools loaded: {agent.tool_count}")
                print()
            elif cmd[0] in ("clear", "cls"):
                saved = _confirm_and_save(agent)
                agent.clear_conversation()
                if saved:
                    print("  History cleared (conversation saved to KB).")
                else:
                    print("  History cleared (not saved).")
                print()
            elif cmd[0] == "save":
                conv_id = agent.save_conversation()
                if conv_id:
                    print(f"  Conversation saved: {conv_id}")
                else:
                    print("  Nothing to save.")
                print()
            elif cmd[0] == "kb":
                if agent.kb:
                    stats = agent.kb.get_stats()
                    print()
                    print("  \033[1mKnowledge Base:\033[0m")
                    print(f"  Conversations: {stats['conversations']}")
                    print(f"  BM25 chunks:   {stats['bm25_chunks']}")
                    print(f"  Storage:       {stats['storage_dir']}")
                    print()
                else:
                    print("  Knowledge base not available.")
                    print()
            elif cmd[0] in ("history", "hist"):
                convs = agent.list_conversations()
                print()
                if not convs:
                    print("  No archived conversations.")
                else:
                    print("  \033[1mConversations:\033[0m")
                    for meta in convs[:20]:
                        title = meta.get("title") or "(untitled)"
                        print(f"  \033[36m{meta['conversation_id']}\033[0m  "
                              f"{meta.get('updated_at', '')[:19]}  "
                              f"{meta.get('message_count', 0):>3} msgs  {title}")
                    print()
            elif cmd[0] == "open":
                if len(cmd) < 2:
                    print("  Usage: /open <conversation_id>")
                    print()
                else:
                    try:
                        messages = agent.open_conversation(cmd[1])
                    except KeyError as e:
                        print(f"  {e}")
                        print()
                    else:
                        print(f"  Opened {cmd[1]} ({len(messages)} messages).")
                        for message in messages[-8:]:
                            role = "You" if message.type == "human" else "AI"
                            text = (message.content if isinstance(message.content, str)
                                    else str(message.content))
                            print(f"  \033[90m[{role}]\033[0m {text[:160]}")
                        print()
            elif cmd[0] == "run":
                # Direct tool invocation: /run scan_network
                if len(cmd) < 2:
                    print("  Usage: /run <tool_name> [key=value ...]")
                    print("  e.g.: /run scan_network")
                    print("  e.g.: /run run_command command=ipconfig")
                    print()
                else:
                    tool_name = cmd[1]
                    tool = agent.tools.get(tool_name)
                    if tool is None:
                        print(f"  Unknown tool: {tool_name}")
                        print("  Use /tools to list available tools.")
                        print()
                    else:
                        args = {}
                        for arg in cmd[2:]:
                            if "=" in arg:
                                k, v = arg.split("=", 1)
                                try:
                                    args[k] = int(v)
                                except ValueError:
                                    args[k] = v
                        print()
                        print(f"  \033[90m[run] {tool_name}({args})\033[0m")
                        result = tool.execute(args)
                        try:
                            parsed = json.loads(result)
                            print(f"  \033[90m->\033[0m {json.dumps(parsed, ensure_ascii=False, indent=2)}")
                        except Exception:
                            print(f"  \033[90m->\033[0m {result}")
                        print()
            else:
                print(f"  Unknown command: /{cmd[0]}")
            continue

        # Run agent
        print()
        display_stream(agent.run_stream(user_input))
        print()


# ---- Main ----

def main():
    make_console_safe()

    parser = argparse.ArgumentParser(
        description="🛡️  AI Security Guardian — CLI Agent",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python agent_cli.py "scan network"
  python agent_cli.py --chat
  python agent_cli.py --list-tools
  python agent_cli.py --config my_config.yaml --chat
        """,
    )
    parser.add_argument("query", nargs="?", help="Natural language security query")
    parser.add_argument("--chat", "-c", action="store_true", help="Interactive chat mode")
    parser.add_argument("--list-tools", "-l", action="store_true", help="List available tools")
    parser.add_argument("--config", default=None, help="Path to config.yaml")
    parser.add_argument("--model", "-m", default=None, help="Force specific LLM provider")
    parser.add_argument("--yes", "-y", action="store_true",
                        help="自动批准 run_command / install_skill 等敏感工具，不再逐次确认")
    parser.add_argument("--lockdown", action="store_true",
                        help="启动自检发现 CRITICAL 问题就拒绝启动（也可在配置里开 agent.lockdown_on_critical）")
    args = parser.parse_args()

    setup_logging()

    # Load config
    config_path = args.config or str(Path(__file__).parent / "pc_agent" / "config.yaml")
    config = AgentConfig.from_config_file(config_path)

    # Override with CLI args
    if args.model:
        for p in config.providers:
            p.enabled = (p.name == args.model)
    config.system_prompt = config.system_prompt or ""  # Will use DEFAULT

    # 审批模式归一化：显式 --yes 才自动放行；否则没有可交互 stdin（管道/重定向/
    # 服务化）时降级为自动拒绝 —— fail-closed，见 agent/graph.resolve_approval_mode。
    # GUI 侧是人在场（QMessageBox），不走这条路径。
    if args.yes:
        config.approval_mode = "auto_approve"
    else:
        config.approval_mode = resolve_approval_mode(config)

    # Create agent
    tools = create_tool_registry()

    # Initialize knowledge base (纯 BM25；Markdown 是事实源，索引按需重建)
    kb = None
    if config.knowledge_base_enabled:
        try:
            kb = get_knowledge_base(persist_dir=config.knowledge_base_dir or None)
            stats = kb.get_stats()
            print(f"  \033[90m知识库: {stats['conversations']} 对话, "
                  f"{stats['bm25_chunks']} 个 BM25 分块\033[0m", file=sys.stderr)
        except Exception as e:
            print(f"  \033[90m知识库初始化跳过: {e}\033[0m", file=sys.stderr)

    # 启动熔断（opt-in）：默认关闭，开了才在严重问题面前拒绝启动
    if args.lockdown or config.lockdown_on_critical:
        from agent.self_audit import SelfAuditor
        fatal = [i for i in SelfAuditor().quick_check().get("issues", [])
                 if i.get("severity") == "CRITICAL"]
        if fatal:
            print("\n  \033[31m🚫 启动已中止：自检发现严重问题，且已开启熔断\033[0m", file=sys.stderr)
            for issue in fatal[:8]:
                print(f"     🔴 {issue.get('issue') or issue.get('file') or issue}", file=sys.stderr)
            print("\n     确认无误后：去掉 --lockdown；若只是改过代码导致基线过期，"
                  "运行 python generate_integrity_manifest.py 重建基线即可。\n", file=sys.stderr)
            sys.exit(2)

    agent = AgentCore(config, tools, knowledge_base=kb)

    # Dispatch
    if args.list_tools:
        print_tools(agent)
    elif args.chat:
        run_chat_mode(agent)
    elif args.query:
        run_single_query(agent, args.query)
    else:
        # Default: chat mode
        run_chat_mode(agent)


if __name__ == "__main__":
    main()

