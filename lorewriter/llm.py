from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Callable, Protocol

try:
    from openai import AsyncOpenAI
except ModuleNotFoundError:
    AsyncOpenAI = None

from .monitor import Monitor


@dataclass(frozen=True, slots=True)
class ToolCall:
    id: str
    name: str
    arguments: str


@dataclass(frozen=True, slots=True)
class ChatTurn:
    content: str
    tool_calls: list[ToolCall]
    total_tokens: int | None = None


class ChatClient(Protocol):
    async def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        on_text: Callable[[str], None],
    ) -> ChatTurn: ...


class OpenAIChatClient:
    """OpenAI Chat Completions client, compatible with OpenAI-style gateways."""

    def __init__(self, api_key: str, model: str, base_url: str | None = None) -> None:
        if AsyncOpenAI is None:
            raise RuntimeError(
'OpenAI support is optional; install "lorewriter[core]", '
'"lorewriter[tui]", "lorewriter[web]", or "lorewriter[acp]" to enable it.'
            )
        kwargs: dict[str, Any] = {"api_key": api_key, "max_retries": 0}
        if base_url:
            kwargs["base_url"] = base_url
        self.client = AsyncOpenAI(**kwargs)
        self.model = model

    async def close(self) -> None:
        """Close the underlying async HTTP client."""
        await self.client.close()

    async def complete(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        on_text: Callable[[str], None],
    ) -> ChatTurn:
        request: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        if tools:
            request["tools"] = tools
            request["tool_choice"] = "auto"
        stream = await self.client.chat.completions.create(**request)
        content_parts: list[str] = []
        calls: dict[int, dict[str, str]] = {}
        total_tokens: int | None = None

        async for chunk in stream:
            if chunk.usage is not None:
                value = chunk.usage.total_tokens
                total_tokens = value if type(value) is int and value >= 0 else None
            if not chunk.choices:
                continue
            delta = chunk.choices[0].delta
            if delta.content:
                content_parts.append(delta.content)
                on_text(delta.content)
            for delta_call in delta.tool_calls or []:
                index = delta_call.index
                call = calls.setdefault(index, {"id": "", "name": "", "arguments": ""})
                if delta_call.id:
                    call["id"] += delta_call.id
                function = delta_call.function
                if function:
                    if function.name:
                        call["name"] += function.name
                    if function.arguments:
                        call["arguments"] += function.arguments

        return ChatTurn(
            content="".join(content_parts),
            tool_calls=[
                ToolCall(
                    id=call["id"],
                    name=call["name"],
                    arguments=call["arguments"],
                )
                for _, call in sorted(calls.items())
            ],
            total_tokens=total_tokens,
        )


def compact_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
