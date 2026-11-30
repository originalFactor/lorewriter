from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

from rich.text import Text
from textual.app import App, ComposeResult
from textual.containers import Vertical
from textual.widgets import Footer, Header, ProgressBar, RichLog, Static


class TuiMonitor(App[None]):
    """Textual dashboard with one persistent view and incremental session output."""

    CSS = """
    #status { 
        height: 1; 
        padding: 0 2; 
        background: $panel;
        border-bottom: solid $border;
    }
    ProgressBar { 
        margin: 0 1; 
        border: solid $success;
    }
    #activity { 
        height: 1fr; 
        border: thick $accent; 
        background: $surface;
        margin: 1; 
        padding: 1 2;
    }
    """

    TITLE = "📚 Lorewriter · 小说提取"
    SUB_TITLE = "智能世界书与角色卡生成器 · Q / Esc 退出"
    BINDINGS = [("q", "quit", "Quit"), ("escape", "quit", "Quit")]

    def __init__(self, runner: Callable[[], Awaitable[None]], total: int, completed: int = 0) -> None:
        super().__init__()
        self.runner = runner
        self.total = total
        self.completed = completed
        self.error: BaseException | None = None
        self._pending_output: list[str] = []
        self._output_buffer_size = 0  # Track buffer size for efficient flushing
        self._seen_messages: dict[int, int] = {}
        # Dirty flags for batched updates
        self._progress_dirty = False
        self._status_dirty = False
        self._pending_status = ""
        # Cached widget references to avoid repeated query_one calls
        self._status_widget: Static | None = None
        self._progress_widget: ProgressBar | None = None
        self._activity_widget: RichLog | None = None

    def compose(self) -> ComposeResult:
        yield Header()
        with Vertical():
            yield Static("Starting…", id="status")
            yield ProgressBar(total=self.total, show_eta=False, id="progress")
            yield RichLog(id="activity", wrap=True, highlight=False, markup=False)
        yield Footer()

    def on_mount(self) -> None:
        # Cache widget references on mount for performance
        self._status_widget = self.query_one("#status", Static)
        self._progress_widget = self.query_one("#progress", ProgressBar)
        self._activity_widget = self.query_one("#activity", RichLog)
        # Increased interval from 0.08s to 0.12s (33% reduction in update frequency)
        self.set_interval(0.12, self._flush_updates)
        self._set_progress(self.completed)
        self._runner_task = asyncio.create_task(self._run_job())

    async def _run_job(self) -> None:
        try:
            await self.runner()
            self._status(f"Complete · {self.total}/{self.total} chapters")
            self._log("Run complete.")
        except BaseException as exc:
            self.error = exc
            self._status(f"Stopped · {exc}")
            self._log(f"ERROR: {exc}")
        finally:
            self._flush_updates()  # Final flush before exit
            self.exit()

    async def run_harness(self) -> None:
        await self.run_async()
        if self.error is not None:
            raise self.error

    def _status(self, text: str) -> None:
        """Queue status update for batched rendering."""
        self._pending_status = text
        self._status_dirty = True

    def _set_progress(self, completed: int) -> None:
        """Mark progress as dirty for batched update."""
        if self.completed != completed:
            self.completed = completed
            self._progress_dirty = True

    def _log(self, text: str) -> None:
        """Add to output buffer with size tracking."""
        self._pending_output.append(text)
        self._output_buffer_size += len(text)

    def _flush_updates(self) -> None:
        """Batch flush all pending updates: output, status, and progress."""
        # Flush output buffer if non-empty
        if self._pending_output:
            # Use join for efficient string concatenation
            text = "".join(self._pending_output)
            self._pending_output.clear()
            self._output_buffer_size = 0
            if self._activity_widget:
                self._activity_widget.write(Text(text))
        
        # Update status if dirty (batched)
        if self._status_dirty and self._status_widget:
            self._status_widget.update(self._pending_status)
            self._status_dirty = False
        
        # Update progress if dirty (batched)
        if self._progress_dirty and self._progress_widget:
            self._progress_widget.update(total=max(self.total, 1), progress=self.completed)
            self._progress_dirty = False
    def on_resume(self, completed: int, total: int, active_chapter: int | None) -> None:
        self.total = total
        self._set_progress(completed)
        detail = f"Resuming chapter {active_chapter}" if active_chapter else "Ready"
        self._status(f"{completed}/{total} chapters complete · {detail}")
        self._log(f"Progress restored: {completed}/{total} chapters complete.")

    def on_chapter_start(self, chapter_index: int, title: str, resumed: bool = False) -> None:
        self._status(f"Chapter {chapter_index}/{self.total} · {title}")
        suffix = " · resumed session" if resumed else " · new session"
        self._log(f"\n── Chapter {chapter_index}/{self.total}: {title}{suffix} ──")

    def on_summary_start(self, chapter_index: int) -> None:
        self._flush_updates()  # Force flush for clean separation
        self._status(f"Chapter {chapter_index}/{self.total} · updating rolling story summary")
        self._log(f"\n── Chapter {chapter_index}: updating cumulative story summary ──")

    def on_input(self, chapter_index: int, request_index: int, messages: list[dict[str, Any]]) -> None:
        start = self._seen_messages.get(chapter_index, 0)
        if start == 0 and request_index > 1:
            start = len(messages)
        self._seen_messages[chapter_index] = len(messages)
        mode = "new session" if start == 0 else "continuation · context retained"
        additions = len(messages) - start
        self._status(
            f"Chapter {chapter_index}/{self.total} · request {request_index} · "
            f"{mode} · +{additions} message(s)"
        )
        # The model receives the full conversation each turn; the monitor intentionally
        # displays only the new messages to avoid repeating a chapter's large prompt.
        for message in messages[start:]:
            role = str(message.get("role", "unknown")).upper()
            calls = message.get("tool_calls", [])
            names = [call.get("function", {}).get("name", "?") for call in calls]
            content = message.get("content") or ""
            if role in {"SYSTEM", "USER"}:
                self._log(f"{role} context: {len(content)} chars; omitted from live view.")
            else:
                self._log(f"{role}: {content}" if content else f"{role}: tool response")
            if names:
                self._log(f"Requested tools: {', '.join(names)}")

    def on_output_delta(self, delta: str) -> None:
        """Buffer streaming deltas; flush on interval."""
        self._pending_output.append(delta)
        self._output_buffer_size += len(delta)
        # Force flush if buffer exceeds 4KB to prevent memory buildup
        if self._output_buffer_size > 4096:
            self._flush_updates()
    def on_tool_call(self, name: str, arguments: dict[str, Any], result: dict[str, Any]) -> None:
        self._flush_updates()  # Ensure output is flushed before tool call
        self._log(f"\nTOOL · {name} {arguments}")
        self._log(f"RESULT · {result}")

    def on_retry(
        self,
        chapter: int,
        request: int | str,
        retry: int,
        retries: int,
        delay: float,
        error: str,
    ) -> None:
        self._status(
            f"Chapter {chapter}/{self.total} · request {request} · "
            f"retry {retry}/{retries} in {delay:g}s"
        )
        self._log(f"Retry {retry}/{retries} after {delay:g}s: {error}")

    def on_chapter_done(self, chapter_index: int) -> None:
        self._flush_updates()  # Ensure all output is visible
        self.completed += 1
        self._set_progress(self.completed)
        self._status(f"Chapter {chapter_index}/{self.total} complete · {self.completed}/{self.total} done")
        self._log(f"\nChapter {chapter_index} complete.")
