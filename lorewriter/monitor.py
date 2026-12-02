from __future__ import annotations

from typing import Any, Protocol


class Monitor(Protocol):
    def on_resume(self, completed: int, total: int, active_chapter: int | None) -> None: ...

    def on_chapter_start(self, chapter_index: int, title: str, resumed: bool = False) -> None: ...

    def on_input(self, chapter_index: int, request_index: int, messages: list[dict[str, Any]]) -> None: ...

    def on_summary_start(self, chapter_index: int) -> None: ...

    def on_output_delta(self, delta: str) -> None: ...

    def on_tool_call(self, name: str, arguments: dict[str, Any], result: dict[str, Any]) -> None: ...

    def on_retry(self, chapter: int, request: int | str, retry: int, retries: int, delay: float, error: str) -> None: ...

    def on_chapter_done(self, chapter_index: int) -> None: ...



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


