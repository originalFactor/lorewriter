from __future__ import annotations

import json
import sys
from datetime import UTC, datetime
from typing import Any, Protocol, TextIO


class Monitor(Protocol):
    def on_resume(self, completed: int, total: int, active_chapter: int | None) -> None: ...

    def on_chapter_start(self, chapter_index: int, title: str, resumed: bool = False) -> None: ...

    def on_input(self, chapter_index: int, request_index: int, messages: list[dict[str, Any]]) -> None: ...

    def on_summary_start(self, chapter_index: int) -> None: ...

    def on_output_delta(self, delta: str) -> None: ...

    def on_tool_call(self, name: str, arguments: dict[str, Any], result: dict[str, Any]) -> None: ...

    def on_retry(self, chapter: int, request: int | str, retry: int, retries: int, delay: float, error: str) -> None: ...

    def on_chapter_done(self, chapter_index: int) -> None: ...


def _message_delta(
    seen: dict[int, int], chapter_index: int, messages: list[dict[str, Any]], request_index: int
) -> tuple[list[dict[str, Any]], bool]:
    start = seen.get(chapter_index, 0)
    if start == 0 and request_index > 1:
        start = len(messages)
    seen[chapter_index] = len(messages)
    return messages[start:], request_index > 1


def _message_summary(message: dict[str, Any], limit: int = 240) -> str:
    role = str(message.get("role", "unknown")).upper()
    content = message.get("content") or ""
    text = " ".join(str(content).split())
    if len(text) > limit:
        text = text[:limit] + "…"
    calls = message.get("tool_calls", [])
    call_names = [call.get("function", {}).get("name", "?") for call in calls]
    details = f" {len(calls)} tool call(s): {', '.join(call_names)}" if calls else ""
    return f"[{role}] {text}{details}"


class ConsoleMonitor:
    """Text monitor that reports only newly appended session context."""

    def __init__(self, stream: TextIO = sys.stdout) -> None:
        self.stream = stream
        self._output_started = False
        self._seen_messages: dict[int, int] = {}

    def on_resume(self, completed: int, total: int, active_chapter: int | None) -> None:
        active = f"; resuming chapter {active_chapter}" if active_chapter else ""
        self.stream.write(f"Progress: {completed}/{total} chapters complete{active}\n")
        self.stream.flush()

    def on_chapter_start(self, chapter_index: int, title: str, resumed: bool = False) -> None:
        state = " (resumed)" if resumed else ""
        self.stream.write(f"\n=== chapter {chapter_index}: {title}{state} ===\n")
        self.stream.flush()

    def on_summary_start(self, chapter_index: int) -> None:
        if self._output_started:
            self.stream.write("\n")
            self._output_started = False
        self.stream.write(f"\n--- chapter {chapter_index} · updating rolling story summary ---\n")
        self.stream.flush()

    def on_input(self, chapter_index: int, request_index: int, messages: list[dict[str, Any]]) -> None:
        if self._output_started:
            self.stream.write("\n")
            self._output_started = False
        delta, continuation = _message_delta(
            self._seen_messages, chapter_index, messages, request_index
        )
        label = "new session context" if not continuation else "new context only"
        self.stream.write(f"\n--- request {request_index} · {label} ---\n")
        if not delta:
            self.stream.write(f"[context unchanged; {len(messages)} messages retained]\n")
        else:
            for message in delta:
                self.stream.write(_message_summary(message) + "\n")
        self.stream.write("--- streamed output ---\n")
        self.stream.flush()

    def on_output_delta(self, delta: str) -> None:
        self.stream.write(delta)
        self.stream.flush()
        self._output_started = True

    def on_tool_call(self, name: str, arguments: dict[str, Any], result: dict[str, Any]) -> None:
        if self._output_started:
            self.stream.write("\n")
            self._output_started = False
        self.stream.write(f"\n[TOOL CALL] {name} {json.dumps(arguments, ensure_ascii=False)}\n")
        self.stream.write(f"[TOOL RESULT] {json.dumps(result, ensure_ascii=False)}\n")
        self.stream.flush()

    def on_retry(self, chapter: int, request: int | str, retry: int, retries: int, delay: float, error: str) -> None:
        self.stream.write(
            f"\n[RETRY] chapter {chapter}, request {request}: "
            f"attempt {retry}/{retries} in {delay:g}s ({error})\n"
        )
        self.stream.flush()

    def on_chapter_done(self, chapter_index: int) -> None:
        if self._output_started:
            self.stream.write("\n")
            self._output_started = False
        self.stream.write(f"=== chapter {chapter_index}: DONE ===\n")
        self.stream.flush()


class JsonlMonitor:
    """Machine-readable event stream with per-request context deltas."""

    def __init__(self, stream: TextIO = sys.stdout) -> None:
        self.stream = stream
        self._seen_messages: dict[int, int] = {}

    def _write(self, event: str, **data: Any) -> None:
        record = {"timestamp": datetime.now(UTC).isoformat(), "event": event, **data}
        self.stream.write(json.dumps(record, ensure_ascii=False) + "\n")
        self.stream.flush()

    def on_resume(self, completed: int, total: int, active_chapter: int | None) -> None:
        self._write("progress", completed=completed, total=total, active_chapter=active_chapter)

    def on_chapter_start(self, chapter_index: int, title: str, resumed: bool = False) -> None:
        self._write("chapter_start", chapter=chapter_index, title=title, resumed=resumed)

    def on_summary_start(self, chapter_index: int) -> None:
        self._write("summary_start", chapter=chapter_index)

    def on_input(self, chapter_index: int, request_index: int, messages: list[dict[str, Any]]) -> None:
        delta, continuation = _message_delta(
            self._seen_messages, chapter_index, messages, request_index
        )
        self._write(
            "input",
            chapter=chapter_index,
            request=request_index,
            continuation=continuation,
            context_messages=len(messages),
            messages=delta,
        )

    def on_output_delta(self, delta: str) -> None:
        self._write("output_delta", delta=delta)

    def on_tool_call(self, name: str, arguments: dict[str, Any], result: dict[str, Any]) -> None:
        self._write("tool_call", name=name, arguments=arguments, result=result)

    def on_retry(self, chapter: int, request: int | str, retry: int, retries: int, delay: float, error: str) -> None:
        self._write(
            "retry", chapter=chapter, request=request, retry=retry,
            retries=retries, delay_seconds=delay, error=error,
        )

    def on_chapter_done(self, chapter_index: int) -> None:
        self._write("chapter_done", chapter=chapter_index)


class NullMonitor:
    def on_resume(self, completed: int, total: int, active_chapter: int | None) -> None:
        pass


    def on_summary_start(self, chapter_index: int) -> None:
        pass
    def on_chapter_start(self, chapter_index: int, title: str, resumed: bool = False) -> None:
        pass

    def on_input(self, chapter_index: int, request_index: int, messages: list[dict[str, Any]]) -> None:
        pass

    def on_output_delta(self, delta: str) -> None:
        pass

    def on_tool_call(self, name: str, arguments: dict[str, Any], result: dict[str, Any]) -> None:
        pass

    def on_retry(self, chapter: int, request: int | str, retry: int, retries: int, delay: float, error: str) -> None:
        pass

    def on_chapter_done(self, chapter_index: int) -> None:
        pass


