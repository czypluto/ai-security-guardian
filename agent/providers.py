"""LLM provider metadata — the single source of truth for provider presets.

Used by:
  * ``agent/config.py``           — loading providers from config.yaml / .env
  * ``pc_agent/llm_settings.py``  — UI settings persistence + masked status
  * ``pc_agent/llm_client.py``    — preset shortcuts
  * ``pc_agent/controller.py``    — mapping provider names to compatibility enum

Only DeepSeek (built-in preset) and custom (user-supplied OpenAI-compatible
endpoint) are supported.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ProviderSpec:
    name: str
    label: str
    env: str
    default_model: str
    default_base_url: str
    priority: int
    max_tokens: int = 1024
    temperature: float = 0.7
    timeout: int = 30
    custom: bool = False


PROVIDERS: dict[str, ProviderSpec] = {
    "deepseek": ProviderSpec(
        name="deepseek",
        label="DeepSeek",
        env="DEEPSEEK_API_KEY",
        default_model="deepseek-chat",
        default_base_url="https://api.deepseek.com/v1",
        priority=0,
    ),
    "custom": ProviderSpec(
        name="custom",
        label="自定义",
        env="CUSTOM_LLM_API_KEY",
        default_model="",
        default_base_url="",
        priority=1,
        max_tokens=1024,
        temperature=0.7,
        timeout=30,
        custom=True,
    ),
}

PROVIDER_NAMES = tuple(PROVIDERS)
