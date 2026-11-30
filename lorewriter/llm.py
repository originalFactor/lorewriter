from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Callable, Protocol

from openai import AsyncOpenAI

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
        kwargs: dict[str, Any] = {"api_key": api_key, "max_retries": 0}
        if base_url:
            kwargs["base_url"] = base_url
        self.client = AsyncOpenAI(**kwargs)
        self.model = model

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
        }
        if tools:
            request["tools"] = tools
            request["tool_choice"] = "auto"
        stream = await self.client.chat.completions.create(**request)
        content_parts: list[str] = []
        calls: dict[int, dict[str, str]] = {}

        async for chunk in stream:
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
        )


def compact_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
