"""DeepSeek API 客户端 - 基于 OpenAI 兼容接口 (异步)"""

import os
from contextvars import ContextVar
from typing import Any

from openai import AsyncOpenAI
from dotenv import load_dotenv

load_dotenv()

API_KEY = os.getenv("DEEPSEEK_API_KEY", "")
API_BASE = os.getenv("DEEPSEEK_API_BASE", "https://api.deepseek.com")
MODEL = os.getenv("DEEPSEEK_MODEL", "deepseek-chat")

_client: AsyncOpenAI | None = None

# ─── Token Usage 累计 (按请求隔离) ─────────────────────────
# 一个对话回合可能多次调用模型（工具循环、summary、重试），
# 用 ContextVar 把本回合所有调用的 usage 累加起来，最后随 done chunk 下发。
# 默认给一个模型上下文窗口预算，供前端计算"使用率"。
CONTEXT_WINDOW = int(os.getenv("DEEPSEEK_CONTEXT_WINDOW", "65536"))

_usage_var: ContextVar[dict[str, Any] | None] = ContextVar("deepseek_token_usage", default=None)


def reset_usage() -> None:
    """在请求开始时重置本回合的 usage 累计器"""
    _usage_var.set({
        "promptTokens": 0,
        "completionTokens": 0,
        "totalTokens": 0,
        "cachedTokens": 0,
        "calls": 0,
        "contextWindow": CONTEXT_WINDOW,
    })


def _accumulate_usage(response: Any) -> None:
    """从 API 响应中提取 usage 并累加到当前请求上下文"""
    usage = getattr(response, "usage", None)
    if usage is None:
        return
    state = _usage_var.get()
    if state is None:
        state = {
            "promptTokens": 0, "completionTokens": 0, "totalTokens": 0,
            "cachedTokens": 0, "calls": 0, "contextWindow": CONTEXT_WINDOW,
        }
        _usage_var.set(state)
    prompt = getattr(usage, "prompt_tokens", 0) or 0
    completion = getattr(usage, "completion_tokens", 0) or 0
    total = getattr(usage, "total_tokens", 0) or (prompt + completion)
    cached = 0
    details = getattr(usage, "prompt_tokens_details", None)
    if details is not None:
        cached = getattr(details, "cached_tokens", 0) or 0
    state["promptTokens"] += prompt
    state["completionTokens"] += completion
    state["totalTokens"] += total
    state["cachedTokens"] += cached
    state["calls"] += 1


def get_usage() -> dict[str, Any] | None:
    """读取本回合累计 usage；没有任何模型调用时返回 None"""
    state = _usage_var.get()
    if state is None or state.get("calls", 0) == 0:
        return None
    return dict(state)


def context_window() -> int:
    return CONTEXT_WINDOW


def get_deepseek_client() -> AsyncOpenAI:
    """获取 DeepSeek API 异步客户端单例"""
    global _client
    if not API_KEY or API_KEY == "your_deepseek_api_key_here":
        raise RuntimeError(
            "DEEPSEEK_API_KEY 未配置。请在 .env 文件中设置有效的 DEEPSEEK_API_KEY。"
        )
    if _client is None:
        _client = AsyncOpenAI(
            api_key=API_KEY,
            base_url=API_BASE,
        )
    return _client


def get_model() -> str:
    """获取模型名称"""
    return MODEL


async def chat_completion(
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None = None,
    temperature: float = 0.1,
    max_tokens: int = 4096,
    timeout: float | None = None,
) -> Any:
    """异步调用 chat completion 接口。

    timeout: 单次请求超时上限 (秒), None 用客户端默认;
    超时抛 APITimeoutError (Exception 子类), 由调用方降级处理。
    """
    client = get_deepseek_client()
    kwargs: dict[str, Any] = {
        "model": MODEL,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    if tools:
        kwargs["tools"] = tools
        kwargs["tool_choice"] = "auto"
    if timeout is not None:
        kwargs["timeout"] = timeout
    response = await client.chat.completions.create(**kwargs)
    _accumulate_usage(response)
    return response


def reset_client() -> None:
    """重置客户端实例"""
    global _client
    _client = None
