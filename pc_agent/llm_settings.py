"""LLM provider settings persistence — independent from HTTP / Agent / Controller.

职责边界：
  * 读取 ``agent.config.AgentConfig`` 得到当前生效的供应商（脱敏展示）；
  * 校验并保存用户输入的 API Key / Endpoint / 模型 / 生成参数；
  * 写入 ``.env``（Key）与 ``config.yaml``（llm.<provider> 配置）。

不依赖 FastAPI/HTTP、不依赖 GuardianController —— 便于单元测试与复用。
"""
from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any, Optional

from agent.providers import PROVIDERS

logger = logging.getLogger("Guardian.LLMSettings")


def _normalize_base_url(url: str) -> str:
    """Validate and normalize an OpenAI-compatible base URL."""
    from urllib.parse import urlparse

    value = str(url or "").strip().rstrip("/")
    if not value:
        raise ValueError("base_url is required")
    parsed = urlparse(value)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("base_url must be an http(s) URL")
    suffix = "/chat/completions"
    if value.endswith(suffix):
        value = value[: -len(suffix)].rstrip("/")
        if not value:
            raise ValueError("base_url must include a host")
    return value


def _parse_optional_int(value, name: str, low: int, high: int):
    if value in (None, ""):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"{name} must be an integer") from None
    if number < low or number > high:
        raise ValueError(f"{name} must be between {low} and {high}")
    return number


def _parse_optional_float(value, name: str, low: float, high: float):
    if value in (None, ""):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{name} must be a number") from None
    if number < low or number > high:
        raise ValueError(f"{name} must be between {low} and {high}")
    return number


def _write_env_value(path: Path, key: str, value: str):
    """在 .env 中写入/替换 KEY=VALUE，保留其它行。"""
    lines: list[str] = []
    if path.exists():
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            lines = []
    prefix = f"{key}="
    replaced = False
    out: list[str] = []
    for line in lines:
        stripped = line.strip()
        if not stripped.startswith("#") and stripped.startswith(prefix):
            if not replaced:
                out.append(f"{key}={value}")
                replaced = True
            continue
        out.append(line)
    if not replaced:
        out.append(f"{key}={value}")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(out).rstrip("\n") + "\n", encoding="utf-8")


class LLMSettingsStore:
    """供应商配置读写（DeepSeek 预设 + 自定义 OpenAI 兼容端点）。"""

    def __init__(self, config_path: Path | str, env_path: Path | str):
        self.config_path = Path(config_path)
        self.env_path = Path(env_path)

    # ---- read ----

    def snapshot(self) -> list[dict[str, Any]]:
        """返回各 provider 的脱敏状态（不暴露完整 API Key）。"""
        from agent.config import AgentConfig

        try:
            cfg = AgentConfig.from_config_file(str(self.config_path))
            by_name = {p.name: p for p in cfg.providers}
        except Exception as e:  # noqa: BLE001
            logger.debug("读取 LLM 配置失败: %s", e)
            by_name = {}

        providers: list[dict[str, Any]] = []
        for name, spec in PROVIDERS.items():
            p = by_name.get(name)
            configured = p is not None
            key_hint = ""
            if configured and p.api_key:
                key_hint = "…" + p.api_key[-4:] if len(p.api_key) > 4 else "已配置"
            providers.append({
                "name": name,
                "label": spec.label,
                "custom": spec.custom,
                "model": p.model if configured else spec.default_model,
                "default_model": spec.default_model,
                "base_url": p.base_url if configured else spec.default_base_url,
                "default_base_url": spec.default_base_url,
                "max_tokens": p.max_tokens if configured else spec.max_tokens,
                "temperature": p.temperature if configured else spec.temperature,
                "timeout": p.timeout if configured else spec.timeout,
                "priority": p.priority if configured else spec.priority,
                "configured": configured,
                "key_hint": key_hint,
            })
        return providers

    # ---- write ----

    def _write_config(self, provider: str, model: Optional[str] = None,
                      base_url: Optional[str] = None,
                      max_tokens: Optional[int] = None,
                      temperature: Optional[float] = None,
                      timeout: Optional[int] = None):
        import yaml

        spec = PROVIDERS[provider]
        cfg: dict = {}
        if self.config_path.exists():
            try:
                loaded = yaml.safe_load(self.config_path.read_text(encoding="utf-8")) or {}
                if isinstance(loaded, dict):
                    cfg = loaded
            except Exception as e:  # noqa: BLE001
                logger.warning("读取配置失败(%s)，将重建 llm 配置", e)
        llm_cfg = cfg.get("llm")
        if not isinstance(llm_cfg, dict):
            llm_cfg = {}
        llm_cfg["enabled"] = True
        pcfg = llm_cfg.get(provider)
        if not isinstance(pcfg, dict):
            pcfg = {}
        pcfg["enabled"] = True
        pcfg["api_key"] = "${" + spec.env + "}"
        if model and model.strip():
            pcfg["model"] = model.strip()
        elif not pcfg.get("model"):
            pcfg["model"] = spec.default_model
        if base_url and base_url.strip():
            pcfg["base_url"] = base_url.strip()
        if max_tokens is not None:
            pcfg["max_tokens"] = int(max_tokens)
        if temperature is not None:
            pcfg["temperature"] = float(temperature)
        if timeout is not None:
            pcfg["timeout"] = int(timeout)
        # 当前保存的 provider 设为最高优先级；其他已启用 provider 降为备选
        pcfg["priority"] = 0
        for other in PROVIDERS:
            if other == provider:
                continue
            others = llm_cfg.get(other)
            if isinstance(others, dict):
                try:
                    cur = int(others.get("priority", 1) or 1)
                except (TypeError, ValueError):
                    cur = 1
                others["priority"] = max(1, cur)
        llm_cfg[provider] = pcfg
        cfg["llm"] = llm_cfg
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        self.config_path.write_text(
            yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False),
            encoding="utf-8",
        )

    def save(self, provider: str, api_key: str, model: Optional[str] = None,
             base_url: Optional[str] = None, max_tokens=None,
             temperature=None, timeout=None) -> list[dict[str, Any]]:
        """Validate + persist settings, then return refreshed provider snapshot."""
        provider = str(provider or "").strip().lower()
        if provider not in PROVIDERS:
            raise ValueError(f"unknown provider: {provider}")
        api_key = str(api_key or "").strip()
        if not api_key:
            raise ValueError("api_key is required")

        spec = PROVIDERS[provider]
        model_val = str(model or "").strip()
        base_val = str(base_url or "").strip()
        parsed_max_tokens = _parse_optional_int(max_tokens, "max_tokens", 1, 131072)
        parsed_temperature = _parse_optional_float(temperature, "temperature", 0.0, 2.0)
        parsed_timeout = _parse_optional_int(timeout, "timeout", 1, 600)

        if spec.custom:
            if not model_val:
                raise ValueError("model is required")
            base_val = _normalize_base_url(base_val)
            if parsed_max_tokens is None:
                parsed_max_tokens = spec.max_tokens
            if parsed_temperature is None:
                parsed_temperature = spec.temperature
            if parsed_timeout is None:
                parsed_timeout = spec.timeout
        elif base_val:
            base_val = _normalize_base_url(base_val)

        _write_env_value(self.env_path, spec.env, api_key)
        os.environ[spec.env] = api_key
        self._write_config(
            provider, model=model_val or None, base_url=base_val or None,
            max_tokens=parsed_max_tokens, temperature=parsed_temperature,
            timeout=parsed_timeout,
        )
        return self.snapshot()
