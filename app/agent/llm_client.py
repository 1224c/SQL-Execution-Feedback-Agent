from collections.abc import Callable
from dataclasses import dataclass
from importlib.util import find_spec
from typing import Protocol

from app.config import LLMConfig


class LLMError(Exception):
    pass


@dataclass(frozen=True)
class LLMReply:
    content: str
    tokens: int | None = None


class LLMClient(Protocol):
    def complete(self, system_prompt: str, user_prompt: str, timeout: float) -> LLMReply: ...


class OpenAIClient:
    def __init__(self, config: LLMConfig):
        self.config = config

    @property
    def available(self) -> bool:
        return bool(self.config.api_key.get_secret_value() and self.config.model and find_spec("openai"))

    def complete(self, system_prompt: str, user_prompt: str, timeout: float) -> LLMReply:
        api_key = self.config.api_key.get_secret_value()
        if not api_key or not self.config.model:
            raise LLMError("LLM_API_KEY and LLM_MODEL are required for repair")
        try:
            from openai import OpenAI, OpenAIError
        except ImportError:
            raise LLMError("Install the repair extra to use the OpenAI client") from None
        try:
            with OpenAI(api_key=api_key, base_url=self.config.base_url, timeout=timeout, max_retries=0) as client:
                response = client.chat.completions.create(
                    model=self.config.model, temperature=self.config.temperature,
                    messages=[
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt},
                    ],
                )
        except OpenAIError as exc:
            status = getattr(exc, "status_code", None)
            suffix = f" (HTTP {status})" if isinstance(status, int) else ""
            # 接口错误响应可能含有请求内容或认证信息，仅保留异常类别和状态。
            raise LLMError(f"{type(exc).__name__}{suffix}") from None
        content = response.choices[0].message.content if response.choices else None
        return LLMReply(content or "", response.usage.total_tokens if response.usage else None)


class MockLLM:
    def __init__(self, handler: Callable[[str, str, float], LLMReply]):
        self.handler = handler

    def complete(self, system_prompt: str, user_prompt: str, timeout: float) -> LLMReply:
        return self.handler(system_prompt, user_prompt, timeout)
