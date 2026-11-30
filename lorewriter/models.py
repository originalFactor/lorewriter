from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any


def utc_now() -> str:
    return datetime.now(UTC).isoformat()


@dataclass(slots=True)
class LoreEntry:
    id: str
    name: str
    content: str
    summary: str = field(default="", kw_only=True)
    isRoleplayable: bool = field(default=False, kw_only=True)
    tags: list[str] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)
    updated_at: str = field(default_factory=utc_now)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> LoreEntry:
        if not isinstance(data, dict):
            raise ValueError("entry must be an object")
        entry_id = str(data.get("id", "")).strip()
        name = str(data.get("name", "")).strip()
        if not entry_id or not name:
            raise ValueError("entry requires non-empty id and name")
        summary = data.get("summary", "")
        if not isinstance(summary, str):
            raise ValueError("entry summary must be a string")
        is_roleplayable = data.get("isRoleplayable", False)
        if not isinstance(is_roleplayable, bool):
            raise ValueError("entry isRoleplayable must be a boolean")
        tags = data.get("tags", [])
        if not isinstance(tags, list) or not all(isinstance(tag, str) for tag in tags):
            raise ValueError("entry tags must be a list of strings")
        metadata = data.get("metadata", {})
        if not isinstance(metadata, dict):
            raise ValueError("entry metadata must be an object")
        return cls(
            id=entry_id,
            name=name,
            content=str(data.get("content", "")),
            summary=summary,
            isRoleplayable=is_roleplayable,
            tags=list(tags),
            metadata=dict(metadata),
            updated_at=str(data.get("updated_at", utc_now())),
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class LoreState:
    worldbook: list[LoreEntry] = field(default_factory=list)
    characters: list[LoreEntry] = field(default_factory=list)

    def to_dict(self) -> dict[str, list[dict[str, Any]]]:
        return {
            "worldbook": [entry.to_dict() for entry in self.worldbook],
            "characters": [entry.to_dict() for entry in self.characters],
        }
