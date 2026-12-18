"""测试多智能体分工表 agent/subagents.py。

核心不变量：
  * 每个内置工具归属于且只归属于一个子智能体（无遗漏、无重复）；
  * 用户要求的四类能力（病毒扫描 / 恶意进程检测 / 漏洞修复 / 安全隔离）各有专门子智能体；
  * 动态注册的外部工具（如 MCP）进入 external_tools 子智能体；
  * 每个子智能体都有系统提示词和委派描述。
"""
from __future__ import annotations

import sys
from unittest.mock import MagicMock, patch

_mock_ctypes = MagicMock()
_mock_ctypes.windll = MagicMock()
_mock_ctypes.windll.shell32 = MagicMock()
_mock_ctypes.windll.shell32.IsUserAnAdmin = MagicMock(return_value=False)
_mock_ctypes.windll.kernel32 = MagicMock()
_mock_ctypes.wintypes = MagicMock()
_mock_ctypes.Structure = type
sys.modules["ctypes"] = _mock_ctypes

from agent.subagents import (  # noqa: E402
    SUBAGENT_SPECS,
    delegate_tool_name,
    delegation_schemas,
    resolve_subagents,
)
from agent.tools import ToolDef, ToolRegistry, create_tool_registry  # noqa: E402


def _builtin_registry() -> ToolRegistry:
    with patch("agent.tools._import_guardian_modules") as mock_import:
        mock_import.side_effect = ImportError("not available")
        return create_tool_registry()


# ---- 分工完整性 ----

def test_every_builtin_tool_owned_by_exactly_one_subagent():
    registry = _builtin_registry()
    # query_history 由 AgentCore 首次注册；把它纳入全集验证完整分工
    registry.register(ToolDef(
        name="query_history", description="history", parameters={}, handler=lambda: {}))
    available = {t.name for t in registry.list_all()}

    owned: list[str] = []
    for spec in SUBAGENT_SPECS:
        owned.extend(spec.tools)

    assert len(owned) == len(set(owned)), "同一个工具不能归属多个子智能体"
    assert set(owned) == available, (
        f"工具归属不完整: 未归属={sorted(available - set(owned))}, "
        f"多出={sorted(set(owned) - available)}"
    )


def test_required_domain_subagents_exist():
    """用户点名的四类能力必须有专门子智能体。"""
    names = {spec.name for spec in SUBAGENT_SPECS}
    assert {"virus_scan", "process_scan", "vulnerability", "isolation"} <= names

    by_name = {spec.name: spec for spec in SUBAGENT_SPECS}
    assert "defender_status" in by_name["virus_scan"].tools
    assert "scan_processes" in by_name["process_scan"].tools
    assert "terminate_process" in by_name["process_scan"].tools
    assert "cve_lookup" in by_name["vulnerability"].tools
    assert "cve_search" in by_name["vulnerability"].tools
    assert "check_firewall" in by_name["isolation"].tools


def test_all_specs_have_prompt_and_description():
    for spec in SUBAGENT_SPECS:
        assert spec.display_name
        assert len(spec.description) > 10
        assert len(spec.system_prompt) > 50
        assert spec.tools, f"{spec.name} 没有任何工具"


# ---- 解析与委派 schema ----

def test_resolve_subagents_filters_by_registry_and_groups_leftovers():
    registry = ToolRegistry()
    registry.register(ToolDef(
        name="scan_network", description="scan", parameters={}, handler=lambda: {}))
    registry.register(ToolDef(
        name="mcp_custom", description="external", parameters={}, handler=lambda: {}))

    resolved = resolve_subagents(registry)
    by_name = {sa.name: sa for sa in resolved}

    assert "network" in by_name
    assert by_name["network"].tools == ("scan_network",)
    assert "external_tools" in by_name
    assert by_name["external_tools"].tools == ("mcp_custom",)
    # 没有可用工具的静态子智能体不应出现
    assert "virus_scan" not in by_name


def test_resolve_keeps_history_agent_when_tool_registered():
    registry = _builtin_registry()
    registry.register(ToolDef(
        name="query_history", description="history", parameters={}, handler=lambda: {}))
    names = {sa.name for sa in resolve_subagents(registry)}
    assert "history" in names


def test_delegation_schemas_are_openai_functions():
    registry = _builtin_registry()
    subagents = resolve_subagents(registry)
    schemas = delegation_schemas(subagents)

    assert len(schemas) == len(subagents)
    names = {s["function"]["name"] for s in schemas}
    assert delegate_tool_name("virus_scan") in names
    assert delegate_tool_name("isolation") in names

    for schema in schemas:
        assert schema["type"] == "function"
        fn = schema["function"]
        assert fn["parameters"]["required"] == ["task"]
        assert fn["parameters"]["properties"]["task"]["type"] == "string"
        assert fn["description"]


def test_delegation_schema_only_accepts_task():
    """子智能体的工具 schema 由 subagent 节点单独 bind，委派 schema 仅有 task 参数。"""
    registry = _builtin_registry()
    subagents = resolve_subagents(registry)
    schemas = delegation_schemas(subagents)
    for schema in schemas:
        props = schema["function"]["parameters"]["properties"]
        assert list(props.keys()) == ["task"]
