from __future__ import annotations

import json
import os
import tempfile
import uuid
from pathlib import Path
from typing import Any, Literal

from .models import LoreEntry, LoreState, utc_now

LoreKind = Literal["worldbook", "characters"]


class StateError(ValueError):
    """A user-correctable lore state or tool argument error."""


class StateStore:
    """Persistent JSON state manipulated by the model's tools.

    Each mutation writes both the in-memory operation result and a complete,
    human-editable JSON document atomically. The harness is sequential, so a
    lock is unnecessary and would only complicate portability.
    """

    _FILES: dict[str, str] = {
        "worldbook": "worldbook.json",
        "characters": "characters.json",
    }

    def __init__(self, root: Path) -> None:
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)
        for kind in self._FILES:
            path = self._path(kind)
            if not path.exists():
                self._write(kind, [])

    def _check_kind(self, kind: str) -> LoreKind:
        if kind not in self._FILES:
            raise StateError("kind must be 'worldbook' or 'characters'")
        return kind  # type: ignore[return-value]

    def _path(self, kind: str) -> Path:
        return self.root / self._FILES[self._check_kind(kind)]

    def _read(self, kind: str) -> list[LoreEntry]:
        payload = json.loads(self._path(kind).read_text(encoding="utf-8"))
        if not isinstance(payload, list):
            raise StateError(f"{self._path(kind)} must contain a JSON array")
        try:
            return [LoreEntry.from_dict(item) for item in payload]
        except (TypeError, ValueError) as exc:
            raise StateError(f"invalid {kind} entry: {exc}") from exc

    def _write(self, kind: str, entries: list[LoreEntry]) -> None:
        path = self._path(kind)
        payload = json.dumps(
            [entry.to_dict() for entry in entries],
            ensure_ascii=False,
            indent=2,
        ) + "\n"
        fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=self.root)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_name, path)
        finally:
            if os.path.exists(temp_name):
                os.unlink(temp_name)

    def snapshot(self) -> LoreState:
        return LoreState(
            worldbook=self._read("worldbook"),
            characters=self._read("characters"),
        )

    def list_entries(self, kind: str) -> list[dict[str, Any]]:
        return [entry.to_dict() for entry in self._read(self._check_kind(kind))]

    def get_entry(self, kind: str, entry_id: str) -> dict[str, Any]:
        for entry in self._read(self._check_kind(kind)):
            if entry.id == entry_id:
                return entry.to_dict()
        raise StateError(f"entry not found: {entry_id}")

    @staticmethod
    def _clean_tags(tags: Any) -> list[str]:
        if tags is None:
            return []
        if not isinstance(tags, list) or not all(isinstance(tag, str) for tag in tags):
            raise StateError("tags must be a list of strings")
        return list(dict.fromkeys(tag.strip() for tag in tags if tag.strip()))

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
        kind = self._check_kind(kind)
        name = name.strip()
        if not name:
            raise StateError("name must not be empty")
        if not isinstance(summary, str) or not summary.strip():
            raise StateError("summary must be a non-empty string")
        if not isinstance(isRoleplayable, bool):
            raise StateError("isRoleplayable must be a boolean")
        entries = self._read(kind)
        entry = LoreEntry(
            id=uuid.uuid4().hex,
            name=name,
            content=content,
            summary=summary.strip(),
            isRoleplayable=isRoleplayable,
            tags=self._clean_tags(tags),
        )
        entries.append(entry)
        self._write(kind, entries)
        return entry.to_dict()

    def update_entry(self, kind: str, entry_id: str, changes: dict[str, Any]) -> dict[str, Any]:
        kind = self._check_kind(kind)
        allowed = {"name", "summary", "content", "isRoleplayable", "tags"}
        unknown = set(changes) - allowed
        if unknown:
            raise StateError(f"unsupported fields: {', '.join(sorted(unknown))}")
        entries = self._read(kind)
        for entry in entries:
            if entry.id == entry_id:
                if "name" in changes:
                    name = str(changes["name"]).strip()
                    if not name:
                        raise StateError("name must not be empty")
                    entry.name = name
                if "content" in changes:
                    entry.content = str(changes["content"])
                if "summary" in changes:
                    summary = changes["summary"]
                    if not isinstance(summary, str) or not summary.strip():
                        raise StateError("summary must be a non-empty string")
                    entry.summary = summary.strip()
                if "isRoleplayable" in changes:
                    if not isinstance(changes["isRoleplayable"], bool):
                        raise StateError("isRoleplayable must be a boolean")
                    entry.isRoleplayable = changes["isRoleplayable"]
                if "tags" in changes:
                    entry.tags = self._clean_tags(changes["tags"])
                entry.updated_at = utc_now()
                self._write(kind, entries)
                return entry.to_dict()
        raise StateError(f"entry not found: {entry_id}")

    def delete_entry(self, kind: str, entry_id: str) -> dict[str, Any]:
        kind = self._check_kind(kind)
        entries = self._read(kind)
        for index, entry in enumerate(entries):
            if entry.id == entry_id:
                deleted = entries.pop(index)
                self._write(kind, entries)
                return {"deleted": True, "entry": deleted.to_dict()}
        raise StateError(f"entry not found: {entry_id}")
