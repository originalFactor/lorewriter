from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True, slots=True)
class Chapter:
    index: int
    title: str
    content: str


# Supports common Chinese and English headings while avoiding a dependency on
# a particular novel site's markup.
_HEADING_RE = re.compile(
    r"(?im)^(?P<title>\s*(?:"
    r"第\s*[0-9零〇一二三四五六七八九十百千万两]+\s*章[^\r\n]*"
    r"|chapter\s+[0-9]+[^\r\n]*"
    r"|[0-9]{1,4}\s*[.、:：-]\s*[^\r\n]+"
    r"))\s*$"
)


def split_text(text: str) -> list[Chapter]:
    """Split plain text into chapters using heading lines.

    A file without recognizable headings is treated as one chapter. Text before
    the first heading becomes a short prologue instead of being discarded.
    """
    if not text.strip():
        return []

    matches = list(_HEADING_RE.finditer(text))
    if not matches:
        return [Chapter(index=1, title="全文", content=text.strip())]

    chapters: list[Chapter] = []
    first_start = matches[0].start()
    prelude = text[:first_start].strip()
    if prelude:
        chapters.append(Chapter(index=1, title="序章", content=prelude))

    for match_index, match in enumerate(matches):
        start = match.end()
        end = matches[match_index + 1].start() if match_index + 1 < len(matches) else len(text)
        title = match.group("title").strip()
        content = text[start:end].strip()
        chapters.append(Chapter(index=len(chapters) + 1, title=title, content=content))

    return chapters


def split_file(path: Path, encoding: str = "utf-8") -> list[Chapter]:
    return split_text(path.read_text(encoding=encoding))
