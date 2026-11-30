from __future__ import annotations

import hashlib
import json
import os
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


class ProgressMismatchError(ValueError):
    """The saved checkpoint belongs to different input or run settings."""


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


class ProgressStore:
    """Atomic per-run checkpoint, including the active model conversation."""

    VERSION = 1
    FILE_NAME = "progress.json"

    def __init__(
        self,
        root: Path,
        source_hash: str,
        run_config: dict[str, Any],
        total_chapters: int,
    ) -> None:
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)
        self.path = root / self.FILE_NAME
        config_hash = hashlib.sha256(
            json.dumps(run_config, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()
        identity = {
            "version": self.VERSION,
            "source_hash": source_hash,
            "config_hash": config_hash,
            "total_chapters": total_chapters,
        }

        if self.path.exists():
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise ValueError(f"cannot read checkpoint {self.path}: {exc}") from exc
            if not isinstance(data, dict):
                raise ValueError(f"checkpoint {self.path} must contain an object")
            for key, expected in identity.items():
                if data.get(key) != expected:
                    raise ProgressMismatchError(
                        "saved progress does not match this novel or run configuration; "
                        "use a separate --output-dir to start a different run"
                    )
            completed = data.get("completed_chapters")
            if not isinstance(completed, list) or not all(
                isinstance(index, int) and 1 <= index <= total_chapters
                for index in completed
            ):
                raise ValueError(f"checkpoint {self.path} has invalid completed_chapters")
            active = data.get("active_chapter")
            messages = data.get("messages")
            requests = data.get("completed_requests", 0)
            if active is not None and (
                not isinstance(active, int)
                or not 1 <= active <= total_chapters
                or not isinstance(messages, list)
                or not isinstance(requests, int)
                or requests < 0
            ):
                raise ValueError(f"checkpoint {self.path} has invalid active chapter")
            self._data = data
            self._data.setdefault("rolling_summary", "")
            self._data.setdefault("chapter_summaries", {})
            self._data.setdefault(
                "active_phase", "extracting" if active is not None else None
            )
            if not isinstance(self._data["rolling_summary"], str) or not isinstance(
                self._data["chapter_summaries"], dict
            ) or not all(
                isinstance(index, str) and isinstance(summary, str)
                for index, summary in self._data["chapter_summaries"].items()
            ):
                raise ValueError(f"checkpoint {self.path} has invalid chapter summaries")
            phase = self._data["active_phase"]
            if (active is None and phase is not None) or (
                active is not None and phase not in {"extracting", "summarizing"}
            ):
                raise ValueError(f"checkpoint {self.path} has invalid active phase")
        else:
            self._data = {
                **identity,
                "completed_chapters": [],
                "active_chapter": None,
                "active_phase": None,
                "completed_requests": 0,
                "messages": None,
                "rolling_summary": "",
                "chapter_summaries": {},
            }
            self._save()

    @property
    def completed_chapters(self) -> set[int]:
        return set(self._data["completed_chapters"])

    @property
    def completed_count(self) -> int:
        return len(self._data["completed_chapters"])

    @property
    def active_chapter(self) -> int | None:
        return self._data["active_chapter"]

    @property
    def active_phase(self) -> str | None:
        return self._data["active_phase"]

    @property
    def rolling_summary(self) -> str:
        return self._data["rolling_summary"]

    @property
    def chapter_summaries(self) -> dict[int, str]:
        return {
            int(index): summary
            for index, summary in self._data["chapter_summaries"].items()
        }

    def begin_chapter(
        self,
        chapter_index: int,
        initial_messages: list[dict[str, Any]],
    ) -> tuple[list[dict[str, Any]], int]:
        if chapter_index in self.completed_chapters:
            raise ValueError(f"chapter {chapter_index} is already complete")
        if self._data["active_chapter"] == chapter_index:
            return self._data["messages"], self._data["completed_requests"]
        self._data["active_chapter"] = chapter_index
        self._data["completed_requests"] = 0
        self._data["messages"] = initial_messages
        self._data["active_phase"] = "extracting"
        self._save()
        return initial_messages, 0

    def checkpoint(self, messages: list[dict[str, Any]], completed_requests: int) -> None:
        if self._data["active_chapter"] is None:
            raise ValueError("no active chapter to checkpoint")
        self._data["messages"] = messages
        self._data["completed_requests"] = completed_requests
        self._save()

    def mark_summary_pending(self) -> None:
        if self._data["active_chapter"] is None:
            raise ValueError("no active chapter to summarize")
        self._data["active_phase"] = "summarizing"
        self._save()

    def _set_chapter_summary(self, chapter_index: int, summary: str) -> None:
        if not 1 <= chapter_index <= self._data["total_chapters"]:
            raise ValueError(f"invalid chapter index: {chapter_index}")
        if not summary.strip():
            raise ValueError("chapter summary must not be empty")
        self._data["chapter_summaries"][str(chapter_index)] = summary.strip()
        self._data["rolling_summary"] = summary.strip()

    def record_chapter_summary(self, chapter_index: int, summary: str) -> None:
        self._set_chapter_summary(chapter_index, summary)
        self._save()

    def complete_chapter(self, chapter_index: int, summary: str | None = None) -> None:
        if self._data["active_chapter"] != chapter_index:
            raise ValueError(f"chapter {chapter_index} is not active")
        completed = self.completed_chapters
        completed.add(chapter_index)
        self._data["completed_chapters"] = sorted(completed)
        if summary is not None:
            self._set_chapter_summary(chapter_index, summary)
        self._data["active_chapter"] = None
        self._data["active_phase"] = None
        self._data["completed_requests"] = 0
        self._data["messages"] = None
        self._save()

    def _save(self) -> None:
        self._data["updated_at"] = datetime.now(UTC).isoformat()
        payload = json.dumps(self._data, ensure_ascii=False, indent=2) + "\n"
        fd, temp_name = tempfile.mkstemp(
            prefix=f".{self.FILE_NAME}.", suffix=".tmp", dir=self.root
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as target:
                target.write(payload)
                target.flush()
                os.fsync(target.fileno())
            os.replace(temp_name, self.path)
        finally:
            if os.path.exists(temp_name):
                os.unlink(temp_name)
