from __future__ import annotations

import json
import os
import re
import tempfile
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from .models import utc_now

DEFAULT_SUMMARY_TOKEN_THRESHOLD = 32000
DEFAULT_SUMMARY_KEEP_TURNS = 8


def validate_summary_settings(threshold: int, keep: int) -> None:
    if type(threshold) is not int or not 0 <= threshold <= 10_000_000:
        raise ValueError("summary_token_threshold must be an integer from 0 to 10000000")
    if type(keep) is not int or not 0 <= keep <= 1000:
        raise ValueError("summary_keep_turns must be an integer from 0 to 1000")




@dataclass(slots=True)
class ChatRecord:
    id: str = field(default_factory=lambda: uuid4().hex)
    created_at: str = field(default_factory=utc_now)
    updated_at: str = field(default_factory=utc_now)
    mode: str = "continuation"
    load_mode: str = "full"
    character_id: str | None = None
    nickname: str = "读者"
    messages: list[dict[str, Any]] = field(default_factory=list)
    summary: str = ""
    summarized_messages: int = 0
    last_total_tokens: int | None = None
    summary_token_threshold: int = DEFAULT_SUMMARY_TOKEN_THRESHOLD
    summary_keep_turns: int = DEFAULT_SUMMARY_KEEP_TURNS

    @property
    def title(self) -> str:
        for message in self.messages:
            if message.get("role") == "user":
                return " ".join(message["content"].split())[:80]
        return "新对话"


def _timestamp(value: Any, name: str) -> datetime:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be an ISO date string")
    try:
        result = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"{name} must be an ISO date string") from exc
    # Human-edited ISO timestamps without an offset are interpreted as UTC.
    return result if result.tzinfo is not None else result.replace(tzinfo=UTC)


def _validate_messages(messages: Any) -> None:
    if not isinstance(messages, list):
        raise ValueError("messages must be an array")
    pending: set[str] = set()
    previous_role: str | None = None
    for index, message in enumerate(messages):
        prefix = f"messages[{index}]"
        if not isinstance(message, dict):
            raise ValueError(f"{prefix} must be an object")
        role = message.get("role")
        if role not in ("user", "assistant", "tool"):
            raise ValueError(f"{prefix} has an invalid role; only user, assistant and tool are allowed")
        if pending and role != "tool":
            raise ValueError(f"{prefix} interrupts unanswered tool calls")
        content = message.get("content")
        if role != "assistant":
            if not isinstance(content, str):
                raise ValueError(f"{prefix}.content must be a string")
            if "tool_calls" in message:
                raise ValueError(f"{prefix}.tool_calls is only valid for assistant messages")
        if role == "tool":
            call_id = message.get("tool_call_id")
            if not isinstance(call_id, str) or call_id not in pending:
                raise ValueError(f"{prefix} has an unpaired tool result")
            pending.remove(call_id)
        else:
            if "tool_call_id" in message:
                raise ValueError(f"{prefix}.tool_call_id is only valid for tool messages")
            if role == "assistant":
                if previous_role not in ("user", "tool"):
                    raise ValueError(f"{prefix} must follow a user message or tool results")
                calls = message.get("tool_calls", [])
                if not isinstance(calls, list):
                    raise ValueError(f"{prefix}.tool_calls must be an array")
                if not isinstance(content, str) and not (content is None and calls):
                    raise ValueError(f"{prefix}.content must be a string, or null with tool calls")
                for call in calls:
                    if not isinstance(call, dict):
                        raise ValueError(f"{prefix} has an invalid tool call")
                    call_id = call.get("id")
                    function = call.get("function")
                    if (
                        not isinstance(call_id, str)
                        or not call_id
                        or call_id in pending
                        or call.get("type") != "function"
                        or not isinstance(function, dict)
                        or not isinstance(function.get("name"), str)
                        or not function["name"]
                        or not isinstance(function.get("arguments"), str)
                    ):
                        raise ValueError(f"{prefix} has an invalid or duplicate tool call")
                    pending.add(call_id)
        previous_role = role
    if pending:
        raise ValueError("messages end with unanswered tool calls")
    # A successful empty model reply adds no assistant message, so a completed
    # history can legitimately end with a user message or paired tool results.


def _validate_payload(payload: Any, session_id: str) -> None:
    if not isinstance(payload, dict):
        raise ValueError("history must contain a JSON object")
    version = payload.get("version")
    if type(version) is not int or version not in (1, 2):
        raise ValueError("unsupported history version; expected 1 or 2")
    fields = {
        "version", "id", "created_at", "updated_at", "mode", "load_mode",
        "character_id", "nickname", "messages",
    }
    if version == 2:
        fields.update({
            "summary", "summarized_messages", "last_total_tokens",
            "summary_token_threshold", "summary_keep_turns",
        })
    if payload.keys() != fields:
        raise ValueError("history must contain exactly the version and ChatRecord fields")
    if payload["id"] != session_id:
        raise ValueError("history id must match its filename")
    _timestamp(payload["created_at"], "created_at")
    _timestamp(payload["updated_at"], "updated_at")
    if payload["mode"] not in ("continuation", "rewrite", "cosplay"):
        raise ValueError("mode must be continuation, rewrite or cosplay")
    if payload["load_mode"] not in ("full", "lazy"):
        raise ValueError("load_mode must be full or lazy")
    if payload["character_id"] is not None and not isinstance(payload["character_id"], str):
        raise ValueError("character_id must be a string or null")
    if not isinstance(payload["nickname"], str):
        raise ValueError("nickname must be a string")
    _validate_messages(payload["messages"])
    if version == 2:
        summary = payload["summary"]
        if not isinstance(summary, str):
            raise ValueError("summary must be a string")
        summarized_messages = payload["summarized_messages"]
        if (
            type(summarized_messages) is not int
            or not 0 <= summarized_messages <= len(payload["messages"])
        ):
            raise ValueError("summarized_messages must be an integer within messages")
        if summarized_messages > 0 and not summary.strip():
            raise ValueError("summary must not be empty when messages are summarized")
        if summary:
            if summarized_messages == 0:
                raise ValueError("summarized_messages must be positive when summary is present")
            if (
                summarized_messages < len(payload["messages"])
                and payload["messages"][summarized_messages].get("role") != "user"
            ):
                raise ValueError("summarized_messages must end at a user-message boundary")
        total_tokens = payload["last_total_tokens"]
        if total_tokens is not None and (type(total_tokens) is not int or total_tokens < 0):
            raise ValueError("last_total_tokens must be a non-negative integer or null")
        validate_summary_settings(
            payload["summary_token_threshold"], payload["summary_keep_turns"]
        )


class ChatHistoryStore:
    """Versioned conversation snapshots; callers save only committed model turns."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def _path(self, session_id: str) -> Path:
        if not isinstance(session_id, str) or re.fullmatch(r"[0-9a-f]{32}", session_id) is None:
            raise ValueError(f"{self.root}: invalid session id {session_id!r}; expected 32 lowercase hex characters")
        return self.root / f"{session_id}.json"

    def save(self, record: ChatRecord) -> None:
        path = self._path(record.id)
        updated_at = utc_now()
        payload = {
            "version": 2,
            "id": record.id,
            "created_at": record.created_at,
            "updated_at": updated_at,
            "mode": record.mode,
            "load_mode": record.load_mode,
            "character_id": record.character_id,
            "nickname": record.nickname,
            "messages": record.messages,
            "summary": record.summary,
            "summarized_messages": record.summarized_messages,
            "last_total_tokens": record.last_total_tokens,
            "summary_token_threshold": record.summary_token_threshold,
            "summary_keep_turns": record.summary_keep_turns,
        }
        try:
            _validate_payload(payload, record.id)
            text = json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{path}: {exc}") from exc
        self.root.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=self.root)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(text)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_name, path)
        finally:
            if os.path.exists(temp_name):
                os.unlink(temp_name)
        record.updated_at = updated_at

    def load(self, session_id: str | None = None) -> ChatRecord:
        if session_id is None:
            sessions = self.list_sessions()
            if not sessions:
                raise ValueError(f"{self.root}: no chat history found")
            return sessions[0]
        path = self._path(session_id)
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            _validate_payload(payload, session_id)
        except (OSError, UnicodeError, ValueError) as exc:
            raise ValueError(f"{path}: {exc}") from exc
        del payload["version"]
        return ChatRecord(**payload)

    def list_sessions(self) -> list[ChatRecord]:
        if not self.root.exists():
            return []
        if not self.root.is_dir():
            raise ValueError(f"{self.root}: history root must be a directory")
        # Sort filenames first so equal timestamps keep ascending session ids.
        sessions = [self.load(path.stem) for path in sorted(self.root.glob("*.json"))]
        sessions.sort(key=lambda record: _timestamp(record.updated_at, "updated_at"), reverse=True)
        return sessions
