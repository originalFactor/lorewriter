"""Novel lore extraction harness and programmatic SDK."""

from .llm import ChatClient, ChatTurn, ToolCall
from .models import LoreEntry, LoreState
from .sdk import ChatResult, ChatSession, LoreWriter

__version__ = "0.1.0"

__all__ = [
    "ChatClient",
    "ChatResult",
    "ChatSession",
    "ChatTurn",
    "LoreEntry",
    "LoreState",
    "LoreWriter",
    "ToolCall",
]
