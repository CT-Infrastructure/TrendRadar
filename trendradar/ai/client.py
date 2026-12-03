# coding=utf-8
"""
AI 客户端模块

基于 LiteLLM 的统一 AI 模型接口
支持 100+ AI 提供商（OpenAI、DeepSeek、Gemini、Claude、国内模型等）
"""

import os
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional

from litellm import completion


# Routed calls never take these from operator extra_params. Model, fallbacks, credentials,
# endpoints and tool permissions come only from the validated route and the operator's ai section.
PROTECTED_ROUTED_KEYS = frozenset({
    "model", "messages", "fallbacks", "context_window_fallback_dict", "api_key", "api_base", "base_url",
    "api_version", "custom_llm_provider", "deployment_id", "organization", "tools", "tool_choice",
    "functions", "function_call", "parallel_tool_calls", "mock_response", "litellm_params",
    "num_retries", "max_retries", "timeout", "max_tokens", "max_completion_tokens", "n", "stream",
})
_PROTECTED_PREFIXES = ("aws_", "vertex_", "azure_", "watsonx_", "api_", "litellm_")


class RouteRejected(ValueError):
    """A routed call named a model outside the operator allowlist."""


@dataclass(frozen=True)
class ChatOutcome:
    content: str
    model: str
    prompt_tokens: Optional[int] = None
    completion_tokens: Optional[int] = None


def _usage_count(usage: Any, name: str) -> Optional[int]:
    value = usage.get(name) if isinstance(usage, dict) else getattr(usage, name, None)
    return value if type(value) is int and value >= 0 else None


class AIClient:
    """统一的 AI 客户端（基于 LiteLLM）"""

    def __init__(self, config: Dict[str, Any]):
        """
        初始化 AI 客户端

        Args:
            config: AI 配置字典
                - MODEL: 模型标识（格式: provider/model_name）
                - API_KEY: API 密钥
                - API_BASE: API 基础 URL（可选）
                - TEMPERATURE: 采样温度
                - MAX_TOKENS: 最大生成 token 数
                - TIMEOUT: 请求超时时间（秒）
                - NUM_RETRIES: 重试次数（可选）
                - FALLBACK_MODELS: 备用模型列表（可选）
                - EXTRA_PARAMS: 透传给 LiteLLM 的额外参数（可选），如
                  extra_headers、top_p、presence_penalty、stop 等
        """
        self.model = config.get("MODEL", "deepseek/deepseek-chat")
        self.api_key = config.get("API_KEY") or os.environ.get("AI_API_KEY", "")
        self.api_base = config.get("API_BASE", "")
        self.temperature = config.get("TEMPERATURE", 1.0)
        self.max_tokens = config.get("MAX_TOKENS", 5000)
        self.timeout = config.get("TIMEOUT", 120)
        self.num_retries = config.get("NUM_RETRIES", 2)
        self.fallback_models = config.get("FALLBACK_MODELS", [])
        # config.yaml 中 ai.extra_params 的透传参数（如自定义请求头）
        self.extra_params = config.get("EXTRA_PARAMS") or {}
        if not isinstance(self.extra_params, dict):
            print(
                "[AI] Configuration error: ai.extra_params must be a mapping; "
                f"received {type(self.extra_params).__name__}; ignored"
            )
            self.extra_params = {}

    def chat(
        self,
        messages: List[Dict[str, str]],
        **kwargs
    ) -> str:
        """
        调用 AI 模型进行对话

        Args:
            messages: 消息列表，格式: [{"role": "system/user/assistant", "content": "..."}]
            **kwargs: 额外参数，会覆盖默认配置

        Returns:
            str: AI 响应内容

        Raises:
            Exception: API 调用失败时抛出异常
        """
        # 构建请求参数
        params = {
            "model": self.model,
            "messages": messages,
            "temperature": kwargs.get("temperature", self.temperature),
            "timeout": kwargs.get("timeout", self.timeout),
            "num_retries": kwargs.get("num_retries", self.num_retries),
        }

        # 添加 API Key
        if self.api_key:
            params["api_key"] = self.api_key

        # 添加 API Base（如果配置了）
        if self.api_base:
            params["api_base"] = self.api_base

        # 添加 max_tokens（如果配置了且不为 0）
        max_tokens = kwargs.get("max_tokens", self.max_tokens)
        if max_tokens and max_tokens > 0:
            params["max_tokens"] = max_tokens

        # 添加 fallback 模型（如果配置了）
        if self.fallback_models:
            params["fallbacks"] = self.fallback_models

        # 合并配置文件中的 extra_params（如自定义请求头 extra_headers），
        # 再用调用方 kwargs 覆盖；两者均不覆盖上方已确定的核心参数，
        # 因此未配置 extra_params 时行为与原先完全一致
        for key, value in {**self.extra_params, **kwargs}.items():
            if key not in params:
                params[key] = value

        # 调用 LiteLLM
        response = completion(**params)

        # 提取响应内容
        # 某些模型/提供商返回 list（内容块）而非 str，统一转为 str
        content = response.choices[0].message.content
        if isinstance(content, list):
            content = "\n".join(
                item.get("text", str(item)) if isinstance(item, dict) else str(item)
                for item in content
            )
        return content or ""

    def chat_routed(
        self,
        messages: List[Dict[str, str]],
        *,
        model: str,
        allowed_models: Iterable[str],
        max_tokens: int,
        timeout: float,
        fallbacks: Iterable[str] = (),
        num_retries: int = 0,
    ) -> ChatOutcome:
        """Call one allowlisted model. There are no free-form keyword arguments.

        The credentials and endpoint come from the operator's ai section only. Fallback models
        outside the allowlist are dropped. Operator extra_params cannot change the model,
        fallbacks, credentials, endpoint, limits or tool permissions.
        """
        allowed = frozenset(allowed_models)
        if not isinstance(model, str) or model not in allowed:
            raise RouteRejected("model is not in the operator allowlist")
        params: Dict[str, Any] = {
            "model": model,
            "messages": messages,
            "temperature": self.temperature,
            "timeout": timeout,
            "num_retries": num_retries,
            "max_tokens": max_tokens,
        }
        if self.api_key:
            params["api_key"] = self.api_key
        if self.api_base:
            params["api_base"] = self.api_base
        approved = [m for m in dict.fromkeys(fallbacks) if m in allowed and m != model]
        if approved:
            params["fallbacks"] = approved
        for key, value in self.extra_params.items():
            if (isinstance(key, str) and key not in params and key not in PROTECTED_ROUTED_KEYS
                    and not key.startswith(_PROTECTED_PREFIXES)):
                params[key] = value

        response = completion(**params)
        content = response.choices[0].message.content
        if isinstance(content, list):
            content = "\n".join(
                item.get("text", str(item)) if isinstance(item, dict) else str(item)
                for item in content
            )
        usage = getattr(response, "usage", None)
        used_model = getattr(response, "model", None)
        return ChatOutcome(
            content=content or "",
            model=used_model if isinstance(used_model, str) and used_model else model,
            prompt_tokens=_usage_count(usage, "prompt_tokens") if usage is not None else None,
            completion_tokens=_usage_count(usage, "completion_tokens") if usage is not None else None,
        )

    def validate_config(self) -> tuple[bool, str]:
        """
        验证配置是否有效

        Returns:
            tuple: (是否有效, 错误信息)
        """
        if not self.model:
            return False, "AI model is not configured (model)"

        if not self.api_key:
            return False, "AI API key is not configured. Set it in config.yaml or the AI_API_KEY environment variable."

        # 验证模型格式（应该包含 provider/model）
        if "/" not in self.model:
            return False, f"Invalid model format: {self.model}; expected 'provider/model' (for example 'deepseek/deepseek-chat')"

        return True, ""
