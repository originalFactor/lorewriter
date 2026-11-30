from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import inspect
import json
import math
import os
import re
import sys
import threading
import uuid
from collections import deque
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Coroutine
from urllib.parse import parse_qs, urlsplit

from .chat import LoreChatSession, build_chat_system_prompt, build_continuation_request, load_lore_state
from .chat_history import (
    DEFAULT_SUMMARY_KEEP_TURNS,
    DEFAULT_SUMMARY_TOKEN_THRESHOLD,
    ChatHistoryStore,
    ChatRecord,
)
from .harness import NovelHarness
from .llm import OpenAIChatClient
from .models import LoreState
from .progress import ProgressStore
from .splitter import Chapter, split_text
from .state import StateStore

_MAX_SOURCE = 32 * 1024 * 1024
_MAX_BODY = 45 * 1024 * 1024
_MAX_LORE_FILE = 32 * 1024 * 1024
_MAX_EVENTS = 2048
_MAX_EVENT_BYTES = 512 * 1024
_MAX_JOBS = 128
_MAX_SESSIONS = 16
_MAX_ACTIVE = 8
_MAX_OUTPUT_CHARACTERS = 1024 * 1024
_STATIC = Path(__file__).with_name("web_static")
_FILES = {"worldbook": "worldbook.json", "characters": "characters.json", "progress": "progress.json"}


class WebError(ValueError):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


def _scrub(message: str, *secrets: str) -> str:
    for secret in secrets:
        if secret:
            message = message.replace(secret, "[redacted]")
    message = re.sub(r"(?i)(bearer\s+)[^\s,;\"']+", r"\1[redacted]", message)
    message = re.sub(r"\bsk-[A-Za-z0-9_-]+", "[redacted]", message)
    message = re.sub(r'''(?i)((?:api[_-]?key|access_token|token|password)["']?\s*[=:]\s*)(["'])(.*?)\2''', r"\1\2[redacted]\2", message)
    message = re.sub(r"(?i)(https?://)[^/\s:@]+:[^/\s@]+@", r"\1[redacted]@", message)
    message = re.sub(r"(?i)((?:api[_-]?key|access_token|token|password)\s*[=:]\s*)[^\s&\"',;]+", r"\1[redacted]", message)
    return message[:2000]


def _text(data: dict[str, Any], key: str, default: Any = "", *, limit: int = 4096, required: bool = False) -> str:
    value = data.get(key, default)
    if value is None:
        value = ""
    if not isinstance(value, (str, Path)):
        raise WebError(f"{key} must be a string")
    value = str(value)
    if len(value) > limit:
        raise WebError(f"{key} is too long (maximum {limit} characters)")
    if required and not value.strip():
        raise WebError(f"{key} must not be empty")
    return value


def _number(data: dict[str, Any], key: str, default: Any, *, maximum: float, integer: bool = False, minimum: float = 0) -> int | float:
    value = data.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise WebError(f"{key} must be a number")
    if not math.isfinite(value) or not minimum <= value <= maximum or (integer and int(value) != value):
        raise WebError(f"{key} must be {'an integer' if integer else 'a number'} between {minimum:g} and {maximum:g}")
    return int(value) if integer else float(value)


def _path(value: str, label: str) -> Path:
    if not value.strip() or "\x00" in value:
        raise WebError(f"{label} must be a non-empty local path")
    return Path(value).expanduser().resolve()


async def _close_client(client: Any) -> None:
    # OpenAIChatClient wraps AsyncOpenAI; injected clients may expose close directly.
    target = getattr(client, "client", client)
    close = getattr(target, "close", None)
    if close is not None:
        result = close()
        if inspect.isawaitable(result):
            await result


@dataclass
class _Job:
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    status: str = "running"
    events: deque[tuple[int, dict[str, Any], int]] = field(default_factory=deque)
    cursor: int = 0
    event_bytes: int = 0
    error: str | None = None
    result: dict[str, Any] | None = None
    task: asyncio.Task[None] | None = None
    started: bool = False
    cancel_requested: bool = False

    def emit(self, event: str, **data: Any) -> None:
        record = {"event": event, **data}
        size = len(json.dumps(record, ensure_ascii=False).encode("utf-8"))
        self.cursor += 1
        self.events.append((self.cursor, record, size))
        self.event_bytes += size
        while len(self.events) > _MAX_EVENTS or self.event_bytes > _MAX_EVENT_BYTES:
            self.event_bytes -= self.events.popleft()[2]

    def snapshot(self, after: int) -> dict[str, Any]:
        events: list[dict[str, Any]] = []
        cursor = max(after, self.events[0][0] - 1) if self.events else self.cursor
        size = 0
        for index, record, length in self.events:
            if index <= after:
                continue
            if events and (len(events) >= 256 or size + length > 64 * 1024):
                break
            events.append(record)
            cursor = index
            size += length
        result: dict[str, Any] = {"id": self.id, "status": self.status, "events": events, "cursor": min(cursor, self.cursor)}
        if self.error is not None:
            result["error"] = self.error
        if self.result is not None:
            result["result"] = self.result
        return result


class _Monitor:
    def __init__(self, job: _Job, secret: str) -> None:
        self.job = job
        self.secret = secret
        self.output_characters = 0

    def on_resume(self, completed: int, total: int, active_chapter: int | None) -> None:
        self.job.emit("progress", completed=completed, total=total, active_chapter=active_chapter)

    def on_chapter_start(self, chapter_index: int, title: str, resumed: bool = False) -> None:
        self.job.emit("chapter_start", chapter=chapter_index, title=title[:500], resumed=resumed)

    def on_summary_start(self, chapter_index: int) -> None:
        self.job.emit("summary_start", chapter=chapter_index)
        self.output_characters = 0

    def on_input(self, chapter_index: int, request_index: int, messages: list[dict[str, Any]]) -> None:
        self.job.emit("input", chapter=chapter_index, request=request_index, context_messages=len(messages))
        self.output_characters = 0

    def on_output_delta(self, delta: str) -> None:
        self.output_characters += len(delta)
        if self.output_characters > _MAX_OUTPUT_CHARACTERS:
            raise ValueError("model output exceeded the 1 MiB character limit for one request")
        # Limit each event as well as total retention, including pathological gateways.
        for offset in range(0, min(len(delta), _MAX_EVENT_BYTES), 4096):
            self.job.emit("output_delta", delta=delta[offset:offset + 4096])

    def on_tool_call(self, name: str, arguments: dict[str, Any], result: dict[str, Any]) -> None:
        self.job.emit("tool_call", name=name[:200])

    def on_retry(self, chapter: int, request: int | str, retry: int, retries: int, delay: float, error: str) -> None:
        self.job.emit("retry", chapter=chapter, request=request, retry=retry, retries=retries, delay_seconds=delay, error=_scrub(error, self.secret))

    def on_chapter_done(self, chapter_index: int) -> None:
        self.job.emit("chapter_done", chapter=chapter_index)


@dataclass
class _Chat:
    state: LoreState
    session: LoreChatSession
    client: Any
    secret: str
    model: str
    base_url: str | None
    busy: str | None = None


class _Application:
    """All mutable application state and model clients belong to one event loop."""

    def __init__(self, defaults: dict[str, Any]) -> None:
        roleplay = defaults.get("roleplay_character") or defaults.get("roleplay") or ""
        mode = defaults.get("mode") or ("rewrite" if defaults.get("rewrite") else "roleplay" if roleplay else "continuation")
        self.secret = str(defaults.get("api_key") or os.getenv("OPENAI_API_KEY") or "")
        self.config = {
            "model": defaults.get("model") or os.getenv("LOREWRITER_MODEL", "gpt-4o-mini"),
            "base_url": defaults.get("base_url") if defaults.get("base_url") is not None else os.getenv("OPENAI_BASE_URL"),
            "has_api_key": bool(self.secret),
            "novel_path": str(defaults.get("novel_path") or defaults.get("novel") or ""),
            "output_dir": str(defaults.get("output_dir") or "lore-output"),
            "lore_dir": str(defaults.get("lore_dir") or defaults.get("output_dir") or "lore-output"),
            "load_mode": defaults.get("load_mode") or "full",
            "summary_token_threshold": DEFAULT_SUMMARY_TOKEN_THRESHOLD if defaults.get("summary_token_threshold") is None else defaults["summary_token_threshold"],
            "summary_keep_turns": DEFAULT_SUMMARY_KEEP_TURNS if defaults.get("summary_keep_turns") is None else defaults["summary_keep_turns"],
            "initial_view": defaults.get("initial_view", "extract"),
            "instruction": defaults.get("instruction", "提取本章新增或确认的世界观和角色信息。"),
            "encoding": defaults.get("encoding", "utf-8"),
            "max_tool_rounds": defaults.get("max_tool_rounds", 8),
            "retries": defaults.get("retries", 4),
            "retry_base_delay": defaults.get("retry_base_delay", 1.0),
            "retry_max_delay": defaults.get("retry_max_delay", 30.0),
            "mode": mode,
            "roleplay_character": str(roleplay),
            "resume": defaults.get("resume"),
        }
        self.jobs: dict[str, _Job] = {}
        self.chats: dict[str, _Chat] = {}
        self.output_locks: set[Path] = set()
        self.closing = False
        self._lifecycle = threading.Lock()
        self._accepting = True
        self._requests: set[Any] = set()
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self._run_loop, name="lorewriter-models", daemon=True)
        self.thread.start()

    def _run_loop(self) -> None:
        asyncio.set_event_loop(self.loop)
        self.loop.run_forever()
        self.loop.close()

    def call(self, operation: Coroutine[Any, Any, Any]) -> Any:
        with self._lifecycle:
            if not self._accepting:
                operation.close()
                raise WebError("server is shutting down", 503)
            future = asyncio.run_coroutine_threadsafe(operation, self.loop)
            self._requests.add(future)

        def finished(done: Any) -> None:
            with self._lifecycle:
                self._requests.discard(done)

        future.add_done_callback(finished)
        return future.result()

    def _source(self, data: dict[str, Any]) -> tuple[bytes, list[Chapter], str]:
        encoding = _text(data, "encoding", self.config["encoding"], limit=100, required=True)
        if "novel_base64" in data:
            encoded = _text(data, "novel_base64", limit=_MAX_BODY)
            try:
                raw = base64.b64decode(encoded, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise WebError("novel_base64 must contain valid base64 file bytes") from exc
        else:
            path = _path(_text(data, "novel_path", self.config["novel_path"], required=True), "novel_path")
            if not path.is_file():
                raise WebError(f"novel file does not exist: {path}")
            with path.open("rb") as source:
                raw = source.read(_MAX_SOURCE + 1)
        if len(raw) > _MAX_SOURCE:
            raise WebError("novel exceeds the 32 MiB source limit")
        try:
            text = raw.decode(encoding)
        except (LookupError, UnicodeError) as exc:
            raise WebError(f"cannot decode novel using {encoding}; choose its original text encoding") from exc
        # Match Path.read_text's universal newlines, while hashing original bytes.
        chapters = split_text(text.replace("\r\n", "\n").replace("\r", "\n"))
        if not chapters:
            raise WebError("novel contains no text")
        return raw, chapters, encoding

    def _credentials(self, data: dict[str, Any]) -> tuple[str, str, str | None]:
        model = _text(data, "model", self.config["model"], limit=256, required=True).strip()
        key = _text(data, "api_key", limit=4096).strip() or self.secret
        if not key:
            raise WebError("missing API key: enter a key or set OPENAI_API_KEY before starting the server")
        base_url = _text(data, "base_url", self.config["base_url"], limit=2048).strip()
        if not base_url:
            base_url = "" if self.config["base_url"] == "" else None
        if base_url:
            try:
                parsed = urlsplit(base_url)
                if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
                    raise ValueError
                parsed.port
            except ValueError as exc:
                raise WebError("base_url must be an http(s) URL without credentials, query, or fragment") from exc
        return key, model, base_url

    def _reserve_job(self) -> _Job:
        if sum(job.status == "running" for job in self.jobs.values()) >= _MAX_ACTIVE:
            raise WebError("too many active jobs; finish or cancel a job first", 409)
        while len(self.jobs) >= _MAX_JOBS:
            old = next((key for key, job in self.jobs.items() if job.status != "running"), None)
            if old is None:
                raise WebError("job capacity reached", 409)
            del self.jobs[old]
        return _Job()

    def _start(self, job: _Job, operation: Callable[[], Coroutine[Any, Any, dict[str, Any]]], cleanup: Callable[[], None], secret: str) -> dict[str, str]:
        async def run() -> None:
            job.started = True
            try:
                if job.cancel_requested:
                    raise asyncio.CancelledError
                job.result = await operation()
                job.status = "completed"
            except asyncio.CancelledError:
                job.status = "cancelled"
            except Exception as exc:
                job.error = _scrub(str(exc) or type(exc).__name__, secret, self.secret)
                job.status = "failed"
            finally:
                cleanup()
                job.emit("done", status=job.status)

        self.jobs[job.id] = job
        job.task = self.loop.create_task(run())
        return {"job_id": job.id}

    def _load_lore(self, data: dict[str, Any], *, usable: bool = False) -> tuple[Path, LoreState]:
        root = _path(_text(data, "lore_dir", self.config["lore_dir"], required=True), "lore_dir")
        if not root.is_dir():
            raise WebError(f"lore directory does not exist: {root}")
        found = False
        for filename in ("worldbook.json", "characters.json"):
            path = root / filename
            if path.exists():
                found = True
                if not path.is_file() or path.stat().st_size > _MAX_LORE_FILE:
                    raise WebError(f"lore file is not a regular file of at most 32 MiB: {filename}")
        if not found:
            raise WebError("lore directory has no worldbook.json or characters.json")
        state = load_lore_state(root)
        if usable and not (state.worldbook or state.characters):
            raise WebError("lore files contain no entries; extract a novel or select another directory")
        return root, state

    async def dispatch(self, method: str, path: str, query: dict[str, list[str]], data: dict[str, Any]) -> Any:
        if self.closing:
            raise WebError("server is shutting down", 503)
        if method == "GET" and path == "/api/config":
            return self.config
        if method == "POST" and path == "/api/chapters":
            _, chapters, _ = self._source(data)
            return {"chapters": [{"index": chapter.index, "title": chapter.title, "characters": len(chapter.content)} for chapter in chapters], "total_characters": sum(len(chapter.content) for chapter in chapters)}
        if method == "POST" and path == "/api/extractions":
            key, model, base_url = self._credentials(data)
            raw, chapters, encoding = self._source(data)
            root = _path(_text(data, "output_dir", self.config["output_dir"], required=True), "output_dir")
            if root in self.output_locks:
                raise WebError("output directory is busy; wait for its current extraction to finish cancelling", 409)
            job = self._reserve_job()
            mode = _text(data, "mode", self.config["mode"])
            if mode not in ("continuation", "rewrite", "roleplay"):
                raise WebError("mode must be continuation, rewrite, or roleplay")
            roleplay = _text(data, "roleplay_character", self.config["roleplay_character"], limit=500).strip() if mode == "roleplay" else None
            if mode == "roleplay" and not roleplay:
                raise WebError("roleplay_character is required in roleplay mode")
            instruction = _text(data, "instruction", self.config["instruction"], limit=20000)
            rounds = _number(data, "max_tool_rounds", self.config["max_tool_rounds"], maximum=128, integer=True, minimum=1)
            retries = _number(data, "retries", self.config["retries"], maximum=20, integer=True)
            base_delay = _number(data, "retry_base_delay", self.config["retry_base_delay"], maximum=3600)
            max_delay = _number(data, "retry_max_delay", self.config["retry_max_delay"], maximum=3600)
            run_config = {"model": model, "base_url": base_url, "instruction": instruction, "max_tool_rounds": rounds, "encoding": encoding}
            if roleplay is not None:
                run_config["roleplay"] = roleplay
            if mode == "rewrite":
                run_config["rewrite"] = True
            self.output_locks.add(root)
            try:
                # Identity must be checked before StateStore can create lore files.
                progress = ProgressStore(root, hashlib.sha256(raw).hexdigest(), run_config, len(chapters))
                store = StateStore(root)
            except BaseException:
                self.output_locks.discard(root)
                raise

            async def extract() -> dict[str, Any]:
                client = OpenAIChatClient(key, model, base_url)
                try:
                    harness = NovelHarness(client, store, monitor=_Monitor(job, key), instruction=instruction, max_tool_rounds=rounds, progress=progress, max_retries=retries, retry_base_delay=base_delay, retry_max_delay=max_delay, roleplay_character=roleplay, rewrite=mode == "rewrite")
                    await harness.run(chapters)
                    return {"output_dir": str(root)}
                finally:
                    await _close_client(client)

            return self._start(job, extract, lambda: self.output_locks.discard(root), key)
        if method == "GET" and path == "/api/lore":
            _, state = self._load_lore({key: values[-1] for key, values in query.items()})
            return state.to_dict()
        if method == "GET" and path == "/api/download":
            kind = query.get("kind", [""])[-1]
            if kind not in _FILES:
                raise WebError("kind must be worldbook, characters, or progress")
            root = _path(query.get("lore_dir", [self.config["lore_dir"]])[-1], "lore_dir")
            target = root / _FILES[kind]
            if not target.is_file():
                raise WebError(f"{_FILES[kind]} does not exist", 404)
            with target.open("rb") as source:
                payload = source.read(_MAX_LORE_FILE + 1)
            if len(payload) > _MAX_LORE_FILE:
                raise WebError("download exceeds the 32 MiB file limit")
            return payload, _FILES[kind]
        if method == "GET" and path == "/api/chat-history":
            root, _ = self._load_lore({key: values[-1] for key, values in query.items()})
            records = ChatHistoryStore(root / "chat-history").list_sessions()
            return {"sessions": [{"id": record.id, "created_at": record.created_at, "updated_at": record.updated_at, "mode": record.mode, "load_mode": record.load_mode, "character_id": record.character_id, "nickname": record.nickname, "title": record.title} for record in records]}
        if method == "POST" and path == "/api/chats":
            if len(self.chats) >= _MAX_SESSIONS:
                raise WebError("chat session limit reached; reset an unused chat first", 409)
            root, state = self._load_lore(data, usable=True)
            key, model, base_url = self._credentials(data)
            history = ChatHistoryStore(root / "chat-history")
            if "session_id" in data:
                record = history.load(_text(data, "session_id", limit=32).strip() or None)
            else:
                record = ChatRecord()
                record.load_mode = self.config["load_mode"]
            threshold_default = record.summary_token_threshold if "session_id" in data else self.config["summary_token_threshold"]
            keep_default = record.summary_keep_turns if "session_id" in data else self.config["summary_keep_turns"]
            summary_token_threshold = _number(data, "summary_token_threshold", threshold_default, maximum=10_000_000, integer=True)
            summary_keep_turns = _number(data, "summary_keep_turns", keep_default, maximum=1000, integer=True)
            record.summary_token_threshold = summary_token_threshold
            record.summary_keep_turns = summary_keep_turns
            client = OpenAIChatClient(key, model, base_url)
            try:
                session = LoreChatSession(state, client, history_store=history, record=record)
            except BaseException:
                await _close_client(client)
                raise
            chat_id = uuid.uuid4().hex
            self.chats[chat_id] = _Chat(state, session, client, key, model, base_url)
            messages = [{"role": message["role"], "content": message["content"]} for message in record.messages if message.get("role") in ("user", "assistant") and isinstance(message.get("content"), str) and message["content"].strip() and not message.get("tool_calls")]
            return {"chat_id": chat_id, "worldbook_count": len(state.worldbook), "character_count": len(state.characters), "characters": [{"id": entry.id, "name": entry.name, "isRoleplayable": entry.isRoleplayable} for entry in state.characters], "session_id": record.id, "messages": messages, "mode": record.mode, "load_mode": record.load_mode, "character_id": record.character_id, "user_identity": record.nickname, "summary_token_threshold": record.summary_token_threshold, "summary_keep_turns": record.summary_keep_turns, "last_total_tokens": record.last_total_tokens, "summarized_messages": record.summarized_messages}
        job_route = re.fullmatch(r"/api/jobs/([a-f0-9]{32})(/cancel)?", path)
        if job_route:
            job = self.jobs.get(job_route[1])
            if job is None:
                raise WebError("job not found (the server may have restarted)", 404)
            if method == "GET" and not job_route[2]:
                try:
                    after = int(query.get("after", ["0"])[-1])
                except ValueError as exc:
                    raise WebError("after must be a non-negative integer cursor") from exc
                if after < 0 or after > job.cursor:
                    raise WebError("after must be an existing non-negative cursor")
                return job.snapshot(after)
            if method == "POST" and job_route[2]:
                self._cancel(job)
                return {"status": job.status}
        chat_route = re.fullmatch(r"/api/chats/([a-f0-9]{32})(/messages)?", path)
        if chat_route:
            chat = self.chats.get(chat_route[1])
            if chat is None:
                raise WebError("chat session not found; load the lore directory again", 404)
            if method == "DELETE" and not chat_route[2]:
                if chat.busy:
                    raise WebError("chat is busy; cancel its current reply first", 409)
                await _close_client(chat.client)
                del self.chats[chat_route[1]]
                return {"ok": True}
            if method == "POST" and chat_route[2]:
                if chat.busy:
                    raise WebError("chat is busy; wait for the current reply to finish", 409)
                mode = _text(data, "mode", chat.session.record.mode)
                load_mode = _text(data, "load_mode", chat.session.record.load_mode)
                summary_token_threshold = _number(data, "summary_token_threshold", chat.session.record.summary_token_threshold, maximum=10_000_000, integer=True)
                summary_keep_turns = _number(data, "summary_keep_turns", chat.session.record.summary_keep_turns, maximum=1000, integer=True)
                message = _text(data, "message", limit=32000).strip()
                if "writing_task" in data:
                    task = data["writing_task"]
                    if mode not in ("continuation", "rewrite"):
                        raise WebError("writing_task is available only in continuation and rewrite modes")
                    if not isinstance(task, dict):
                        raise WebError("writing_task must be an object")
                    scope = _text(task, "scope", limit=20, required=True)
                    if scope not in ("sentence", "paragraph", "chapter"):
                        raise WebError("writing_task scope must be sentence, paragraph, or chapter")
                    message = build_continuation_request(
                        context=_text(task, "context", limit=28000, required=True),
                        scope=scope,
                        goal=_text(task, "goal", limit=2000),
                        conflict=_text(task, "conflict", limit=2000),
                        target_words=_number(task, "target_words", 1000, maximum=10000, integer=True, minimum=100),
                        additional_instructions=message,
                    )
                elif not message:
                    raise WebError("message must not be empty")
                character_id = _text(data, "character_id", chat.session.record.character_id, limit=256).strip() or None
                identity = _text(data, "user_identity", chat.session.record.nickname, limit=500).strip() or "读者"
                character = next((entry for entry in chat.state.characters if entry.id == character_id), None)
                if mode == "cosplay" and character is None:
                    raise WebError("Cosplay mode requires an existing roleplayable character_id")
                build_chat_system_prompt(chat.state, mode, character if mode == "cosplay" else None, load_mode, identity)
                key, model, base_url = self._credentials({"api_key": chat.secret, "model": chat.model, "base_url": chat.base_url, **data})
                job = self._reserve_job()
                monitor = _Monitor(job, key)
                chat.busy = job.id

                async def reply() -> dict[str, Any]:
                    if (key, model, base_url) != (chat.secret, chat.model, chat.base_url):
                        client = OpenAIChatClient(key, model, base_url)
                        previous = chat.client
                        chat.client = chat.session.client = client
                        chat.secret, chat.model, chat.base_url = key, model, base_url
                        await _close_client(previous)
                    response = await chat.session.reply(message, mode=mode, load_mode=load_mode, character_id=character_id, user_identity=identity, on_text=monitor.on_output_delta, on_tool=lambda name, result: job.emit("tool_call", name=name[:200]), on_round=lambda: job.emit("round_start"), summary_token_threshold=summary_token_threshold, summary_keep_turns=summary_keep_turns, on_summary=lambda: job.emit("context_summary_start"))
                    record = chat.session.record
                    result: dict[str, Any] = {"response": response, "summary_token_threshold": record.summary_token_threshold, "summary_keep_turns": record.summary_keep_turns, "last_total_tokens": record.last_total_tokens, "summarized_messages": record.summarized_messages}
                    try:
                        chat.session.save()
                    except (OSError, ValueError) as exc:
                        result["warning"] = _scrub(f"Reply completed but chat history could not be saved: {exc}", chat.secret, self.secret)
                    return result

                return self._start(job, reply, lambda: setattr(chat, "busy", None), key)
        raise WebError("route not found", 404)

    @staticmethod
    def _cancel(job: _Job) -> None:
        if job.status == "running" and not job.cancel_requested:
            job.cancel_requested = True
            if job.started and job.task is not None:
                job.task.cancel()

    async def _shutdown(self) -> None:
        self.closing = True
        for job in self.jobs.values():
            self._cancel(job)
        tasks = [job.task for job in self.jobs.values() if job.task is not None and not job.task.done()]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        for chat in self.chats.values():
            try:
                await _close_client(chat.client)
            except Exception:
                pass
        self.chats.clear()
        await self.loop.shutdown_asyncgens()
        await self.loop.shutdown_default_executor()

    def close(self) -> None:
        with self._lifecycle:
            if not self._accepting:
                return
            self._accepting = False
            requests = list(self._requests)
        for request in requests:
            try:
                request.result()
            except Exception:
                pass
        try:
            asyncio.run_coroutine_threadsafe(self._shutdown(), self.loop).result()
        finally:
            self.loop.call_soon_threadsafe(self.loop.stop)
            self.thread.join()


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = os.name != "nt"

    def __init__(self, defaults: dict[str, Any], port: int) -> None:
        self._slots = threading.BoundedSemaphore(16)
        self.app: _Application | None = None
        super().__init__(("127.0.0.1", port), _Handler)
        try:
            self.app = _Application(defaults)
        except BaseException:
            super().server_close()
            raise

    def get_request(self) -> Any:
        request, address = super().get_request()
        request.settimeout(15)
        return request, address

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()

    def server_close(self) -> None:
        super().server_close()
        if self.app is not None:
            self.app.close()

    def handle_error(self, request: Any, client_address: Any) -> None:
        # Never log request paths, bodies, or gateway exception details.
        pass


class _Handler(BaseHTTPRequestHandler):
    server: _Server
    protocol_version = "HTTP/1.1"
    server_version = "Lorewriter"
    sys_version = ""

    def log_message(self, format: str, *args: Any) -> None:
        pass

    def _security(self) -> None:
        hosts = self.headers.get_all("Host", [])
        port = self.server.server_address[1]
        allowed = {f"127.0.0.1:{port}", f"localhost:{port}"}
        if port == 80:
            allowed.update(("127.0.0.1", "localhost"))
        if len(hosts) != 1 or hosts[0].lower() not in allowed:
            raise WebError("foreign Host rejected; open the loopback server URL", 403)
        origins = self.headers.get_all("Origin", [])
        if origins and (len(origins) != 1 or origins[0].lower() != "http://" + hosts[0].lower()):
            raise WebError("foreign Origin rejected; use the same-origin local Web UI", 403)
        if self.headers.get("Sec-Fetch-Site", "").lower() == "cross-site":
            raise WebError("cross-site request rejected", 403)

    def _body(self) -> dict[str, Any]:
        if self.headers.get_content_type() != "application/json":
            raise WebError("POST requests require application/json")
        lengths = self.headers.get_all("Content-Length", [])
        if self.headers.get("Transfer-Encoding") or len(lengths) != 1:
            raise WebError("one Content-Length header is required")
        try:
            length = int(lengths[0])
        except ValueError as exc:
            raise WebError("invalid Content-Length") from exc
        if not 0 <= length <= _MAX_BODY:
            raise WebError("request body exceeds the 45 MiB limit", 413)
        raw = self.rfile.read(length)
        if len(raw) != length:
            raise WebError("incomplete request body")
        try:
            data = json.loads(raw)
        except (ValueError, UnicodeError, RecursionError) as exc:
            raise WebError("request body must be valid JSON") from exc
        if not isinstance(data, dict):
            raise WebError("request body must be a JSON object")
        return data

    def _respond(self, status: int, payload: bytes, content_type: str = "application/json; charset=utf-8", filename: str | None = None) -> None:
        self.close_connection = True
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        if filename:
            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(payload)

    def _handle(self) -> None:
        app = self.server.app
        data: dict[str, Any] = {}
        try:
            self._security()
            parsed = urlsplit(self.path)
            if parsed.scheme or parsed.netloc:
                raise WebError("absolute request URLs are not supported")
            if self.command == "POST":
                data = self._body()
            if self.command in ("GET", "HEAD") and parsed.path in ("/", "/extract", "/library", "/chat", "/index.html", "/app.js", "/style.css"):
                filename = parsed.path[1:] if parsed.path in ("/app.js", "/style.css") else "index.html"
                try:
                    payload = (_STATIC / filename).read_bytes()
                except FileNotFoundError as exc:
                    raise WebError("Web UI asset not found; reinstall the package including web_static", 404) from exc
                content_type = {"index.html": "text/html; charset=utf-8", "app.js": "text/javascript; charset=utf-8", "style.css": "text/css; charset=utf-8"}[filename]
                self._respond(200, payload, content_type)
                return
            if app is None:
                raise WebError("server unavailable", 503)
            result = app.call(app.dispatch(self.command, parsed.path, parse_qs(parsed.query, keep_blank_values=True, max_num_fields=32), data))
            if isinstance(result, tuple):
                self._respond(200, result[0], filename=result[1])
            else:
                self._respond(200, json.dumps(result, ensure_ascii=False).encode("utf-8"))
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            self.close_connection = True
        except Exception as exc:
            secret = data.get("api_key", "")
            message = _scrub(str(exc) or type(exc).__name__, app.secret if app else "", secret if isinstance(secret, str) else "")
            status = exc.status if isinstance(exc, WebError) else 400 if isinstance(exc, (ValueError, OSError)) else 500
            try:
                self._respond(status, json.dumps({"error": message}, ensure_ascii=False).encode("utf-8"))
            except (BrokenPipeError, ConnectionResetError, TimeoutError):
                self.close_connection = True

    do_GET = _handle
    do_HEAD = _handle
    do_POST = _handle
    do_DELETE = _handle
    do_OPTIONS = _handle

    def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
        self._respond(code, json.dumps({"error": "unsupported or malformed HTTP request"}).encode("utf-8"))


def create_server(defaults: dict[str, Any], port: int = 0) -> ThreadingHTTPServer:
    """Create a loopback-only server. Run serve_forever, then shutdown/server_close."""
    if isinstance(port, bool) or not isinstance(port, int) or not 0 <= port <= 65535:
        raise ValueError("port must be an integer between 0 and 65535")
    return _Server(dict(defaults), port)


def serve(defaults: dict[str, Any], port: int = 8765) -> int:
    """Run the local Web UI until interrupted, closing model clients and jobs."""
    try:
        server = create_server(defaults, port)
    except (OSError, ValueError) as exc:
        print(f"cannot start local Web UI: {_scrub(str(exc), str(defaults.get('api_key') or ''))}", file=sys.stderr)
        return 2
    print(f"Lorewriter Web UI: http://127.0.0.1:{server.server_address[1]}/", flush=True)
    try:
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        return 130
    finally:
        server.server_close()
    return 0
