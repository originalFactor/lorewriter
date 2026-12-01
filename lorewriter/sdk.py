from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from .llm import ChatClient, OpenAIChatClient
from .monitor import Monitor, NullMonitor
from .progress import ProgressStore, file_sha256
from .splitter import split_file, split_text
from .state import StateStore

if TYPE_CHECKING:
    from .chat_history import ChatRecord
    from .models import LoreState


@dataclass(frozen=True, slots=True)
class ChatResult:
    """The response and persistent session ID produced by :meth:`LoreWriter.chat`."""

    response: str
    session_id: str


class ChatSession:
    """Persistent SDK chat session; each successful reply is saved automatically."""

    def __init__(self, session: Any) -> None:
        self._session = session

    @property
    def id(self) -> str:
        return self._session.record.id

    @property
    def record(self) -> ChatRecord:
        return self._session.record

    @property
    def messages(self) -> list[dict[str, Any]]:
        return self._session.messages

    def save(self) -> None:
        """Persist the current conversation, including after a prior save failure."""
        self._session.save()

    async def reply(
        self,
        text: str,
        *,
        mode: str | None = None,
        load_mode: str | None = None,
        character_id: str | None = None,
        user_identity: str | None = None,
        on_text: Callable[[str], None] | None = None,
        on_tool: Callable[[str, dict[str, Any]], None] | None = None,
        on_round: Callable[[], None] | None = None,
        summary_token_threshold: int | None = None,
        summary_keep_turns: int | None = None,
        on_summary: Callable[[], None] | None = None,
    ) -> str:
        """Generate a reply and save the completed turn to the session history."""
        record = self._session.record
        selected_mode = mode if mode is not None else record.mode
        response = await self._session.reply(
            text,
            mode=selected_mode,
            load_mode=load_mode if load_mode is not None else record.load_mode,
            character_id=(
                character_id if character_id is not None
                else record.character_id if selected_mode == "cosplay"
                else None
            ),
            user_identity=user_identity if user_identity is not None else record.nickname,
            on_text=on_text,
            on_tool=on_tool,
            on_round=on_round,
            summary_token_threshold=summary_token_threshold,
            summary_keep_turns=summary_keep_turns,
            on_summary=on_summary,
        )
        self._session.save()
        return response


class LoreWriter:
    """Programmatic interface to LoreWriter's novel extraction and lore chat.

    Pass either an OpenAI API key or a compatible async ``ChatClient``. A string
    passed to :meth:`process_novel` is novel text; pass a ``Path`` (or use
    :meth:`process_file`) to read a novel from disk.
    """

    def __init__(
        self,
        output_dir: str | Path = "lore-output",
        *,
        api_key: str | None = None,
        model: str | None = None,
        base_url: str | None = None,
        client: ChatClient | None = None,
        monitor: Monitor | None = None,
    ) -> None:
        self.output_dir = Path(output_dir)
        self.api_key = api_key if api_key is not None else os.getenv("OPENAI_API_KEY")
        self.model = model or os.getenv("LOREWRITER_MODEL", "gpt-4o-mini")
        self.base_url = base_url if base_url is not None else os.getenv("OPENAI_BASE_URL")
        self._client = client
        self._owns_client = client is None
        self.monitor = monitor

    async def __aenter__(self) -> LoreWriter:
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        await self.close()

    def _get_client(self) -> ChatClient:
        if self._client is None:
            if not self.api_key:
                raise ValueError("provide api_key or an async ChatClient")
            self._client = OpenAIChatClient(self.api_key, self.model, self.base_url)
        return self._client

    async def close(self) -> None:
        """Close the SDK-owned OpenAI connection pool, if it was initialized."""
        if self._owns_client and isinstance(self._client, OpenAIChatClient):
            client = self._client
            self._client = None
            await client.close()

    def load_lore(self) -> LoreState:
        """Load existing lore files without creating or modifying them."""
        from .chat import load_lore_state

        return load_lore_state(self.output_dir)

    def list_entries(self, kind: str) -> list[dict[str, Any]]:
        """Return all entries of kind ``worldbook`` or ``characters``."""
        return StateStore(self.output_dir).list_entries(kind)

    def get_entry(self, kind: str, entry_id: str) -> dict[str, Any]:
        """Return one lore entry by kind and ID."""
        return StateStore(self.output_dir).get_entry(kind, entry_id)

    def create_entry(
        self,
        kind: str,
        name: str,
        content: str,
        tags: list[str] | None = None,
        *,
        summary: str,
        isRoleplayable: bool,
    ) -> dict[str, Any]:
        """Create and persist a worldbook or character-card entry."""
        return StateStore(self.output_dir).create_entry(
            kind,
            name,
            content,
            tags,
            summary=summary,
            isRoleplayable=isRoleplayable,
        )

    def update_entry(
        self, kind: str, entry_id: str, changes: dict[str, Any]
    ) -> dict[str, Any]:
        """Update and persist supported fields on an existing entry."""
        return StateStore(self.output_dir).update_entry(kind, entry_id, changes)

    def delete_entry(self, kind: str, entry_id: str) -> dict[str, Any]:
        """Delete an entry and return its deletion result."""
        return StateStore(self.output_dir).delete_entry(kind, entry_id)

    async def process_novel(
        self,
        novel: str | Path,
        *,
        instruction: str = "提取本章新增或确认的世界观和角色信息。",
        encoding: str = "utf-8",
        max_tool_rounds: int = 8,
        max_retries: int = 4,
        retry_base_delay: float = 1.0,
        retry_max_delay: float = 30.0,
        roleplay_character: str | None = None,
        rewrite: bool = False,
    ) -> LoreState:
        """Extract lore from text or a ``Path`` and return the saved state.

        Progress is checkpointed in ``output_dir/progress.json`` and compatible
        calls resume automatically. ``rewrite`` and ``roleplay_character`` are
        mutually exclusive, matching the CLI contract.
        """
        if isinstance(novel, Path):
            chapters = split_file(novel, encoding=encoding)
            source_hash = file_sha256(novel)
        elif isinstance(novel, str):
            chapters = split_text(novel)
            source_hash = hashlib.sha256(novel.encode(encoding)).hexdigest()
        else:
            raise TypeError("novel must be text or pathlib.Path")
        if not chapters:
            raise ValueError("novel contains no text")

        normalized_character = (
            roleplay_character.strip() if roleplay_character is not None else None
        )
        if roleplay_character is not None and not normalized_character:
            raise ValueError("roleplay_character must not be empty")
        if rewrite and normalized_character:
            raise ValueError("rewrite mode cannot be combined with a role-play character")
        if max_tool_rounds < 1:
            raise ValueError("max_tool_rounds must be positive")
        if max_retries < 0:
            raise ValueError("max_retries must not be negative")
        if retry_base_delay < 0 or retry_max_delay < 0:
            raise ValueError("retry delays must not be negative")
        client = self._get_client()

        run_config: dict[str, Any] = {
            "model": self.model,
            "base_url": self.base_url,
            "instruction": instruction,
            "max_tool_rounds": max_tool_rounds,
            "encoding": encoding,
        }
        if normalized_character is not None:
            run_config["roleplay"] = normalized_character
        if rewrite:
            run_config["rewrite"] = True

        progress = ProgressStore(
            self.output_dir, source_hash, run_config, len(chapters)
        )
        store = StateStore(self.output_dir)

        from .harness import NovelHarness

        harness = NovelHarness(
            client=client,
            store=store,
            monitor=self.monitor or NullMonitor(),
            instruction=instruction,
            max_tool_rounds=max_tool_rounds,
            progress=progress,
            max_retries=max_retries,
            retry_base_delay=retry_base_delay,
            retry_max_delay=retry_max_delay,
            roleplay_character=normalized_character,
            rewrite=rewrite,
        )
        await harness.run(chapters)
        return store.snapshot()

    async def process_file(self, path: str | Path, **options: Any) -> LoreState:
        """Read and process a novel file; accepts string paths for convenience."""
        return await self.process_novel(Path(path), **options)

    def open_chat(self, session_id: str | None = None) -> ChatSession:
        """Open a new chat session or resume one by its saved session ID."""
        from .chat import LoreChatSession
        from .chat_history import ChatHistoryStore

        history_store = ChatHistoryStore(self.output_dir / "chat-history")
        record = history_store.load(session_id) if session_id is not None else None
        session = LoreChatSession(
            self.load_lore(),
            self._get_client(),
            history_store=history_store,
            record=record,
        )
        return ChatSession(session)

    async def chat(
        self,
        text: str,
        *,
        session_id: str | None = None,
        mode: str | None = None,
        load_mode: str | None = None,
        character_id: str | None = None,
        user_identity: str | None = None,
        on_text: Callable[[str], None] | None = None,
        on_tool: Callable[[str, dict[str, Any]], None] | None = None,
        summary_token_threshold: int | None = None,
        summary_keep_turns: int | None = None,
    ) -> ChatResult:
        """Send one chat turn, persist it, and return its reusable session ID."""
        session = self.open_chat(session_id)
        response = await session.reply(
            text,
            mode=mode,
            load_mode=load_mode,
            character_id=character_id,
            user_identity=user_identity,
            on_text=on_text,
            on_tool=on_tool,
            summary_token_threshold=summary_token_threshold,
            summary_keep_turns=summary_keep_turns,
        )
        return ChatResult(response=response, session_id=session.id)
