"""Tool framework primitives — ToolDef, ToolRegistry, schema helpers.

与 ``agent/tools.py`` 的内置工具实现解耦：图编排、适配层与测试只需要这层
抽象；内置工具的业务实现与注册表工厂留在 ``agent/tools.py``。
"""
from __future__ import annotations

import json
from typing import Callable

# ---- Tool Definition ----

def _is_admin() -> bool:
    try:
        import ctypes
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def schema_properties(parameters: dict) -> dict:
    """拷贝参数定义并剥离内部约定的 ``required`` 布尔键。

    ``ToolDef.parameters`` 用紧凑写法 ``{"pid": {"type": "integer",
    "required": True}}``。这里的 ``required`` 是**本项目的**约定，不是合法
    JSON Schema —— 标准里 ``required`` 是对象级的字符串数组，属性上放布尔值
    会被严格 provider（如 DeepSeek）以 400 拒绝。因此只在生成 schema 时剥离。
    """
    out: dict = {}
    for name, spec in (parameters or {}).items():
        if isinstance(spec, dict):
            out[name] = {k: v for k, v in spec.items() if k != "required"}
        else:
            out[name] = spec
    return out


class ToolDef:
    """Tool definition with JSON Schema for function calling."""
    def __init__(self, name: str, description: str, parameters: dict,
                 handler: Callable, require_admin: bool = False,
                 requires_approval: bool = False, risk_level: str = "safe"):
        self.name = name
        self.description = description
        self.parameters = parameters
        self.handler = handler
        self.require_admin = require_admin
        # 审批闸门基线：为 True 时, agent/graph.py 的 approval 节点会在执行前用
        # interrupt() 暂停等人工批准。
        # 刻意**不**写进 to_openai_schema() —— 那是给模型看的，既不该暴露内部策略，
        # 严格 provider 也会因未知字段报错。
        self.requires_approval = requires_approval
        # safe | caution | sensitive | dangerous —— 仅用于展示/日志/审批文案
        self.risk_level = risk_level

    def to_openai_schema(self) -> dict:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": {
                    "type": "object",
                    "properties": schema_properties(self.parameters),
                    "required": [k for k, v in self.parameters.items()
                                 if isinstance(v, dict) and v.get("required", False)],
                },
            },
        }

    def execute(self, arguments: dict) -> str:
        if self.require_admin and not _is_admin():
            return json.dumps({"error": "Admin privileges required"}, ensure_ascii=False)
        try:
            result = self.handler(**arguments)
            if isinstance(result, dict):
                return json.dumps(result, ensure_ascii=False, default=str)
            return str(result)
        except Exception as e:
            return json.dumps({"error": str(e)}, ensure_ascii=False)


# ---- Tool Registry ----

class ToolRegistry:
    """Register and execute tools."""

    def __init__(self):
        self._tools: dict[str, ToolDef] = {}
        self._mcp_tools: dict[str, dict] = {}  # MCP-discovered tools

    def register(self, tool: ToolDef):
        self._tools[tool.name] = tool

    def get(self, name: str) -> ToolDef | None:
        return self._tools.get(name) or self._mcp_tools.get(name)

    def list_all(self) -> list[ToolDef]:
        """All tools (built-in + MCP)."""
        return list(self._tools.values())

    def get_schemas(self) -> list[dict]:
        """Get OpenAI function calling schemas for all tools."""
        return [t.to_openai_schema() for t in self._tools.values()]

    def execute(self, name: str, arguments: dict) -> str:
        tool = self.get(name)
        if tool is None:
            return json.dumps({"error": f"Unknown tool: {name}"})
        if isinstance(tool, ToolDef):
            return tool.execute(arguments)
        # MCP tool
        return self._execute_mcp(name, arguments)

    def _execute_mcp(self, name: str, arguments: dict) -> str:
        return json.dumps({"error": f"MCP tool '{name}' not connected"}, ensure_ascii=False)
