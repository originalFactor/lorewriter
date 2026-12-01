from __future__ import annotations

import asyncio

from lorewriter import ChatResult, ChatSession, LoreWriter
from lorewriter.llm import ChatTurn


class FakeClient:
    def __init__(self) -> None:
        self.calls = 0

    async def complete(self, messages, tools, on_text):
        self.calls += 1
        on_text("完成")
        return ChatTurn("完成", [])


def test_sdk_processes_memory_text_and_resumes(tmp_path) -> None:
    client = FakeClient()
    writer = LoreWriter(tmp_path, client=client)

    state = asyncio.run(writer.process_novel("第一章\n灰门出现。"))
    assert state.worldbook == []
    assert (tmp_path / "progress.json").exists()
    first_calls = client.calls

    resumed = asyncio.run(writer.process_novel("第一章\n灰门出现。"))
    assert resumed.to_dict() == state.to_dict()
    assert client.calls == first_calls


def test_sdk_chat_persists_and_resumes_session(tmp_path) -> None:
    (tmp_path / "worldbook.json").write_text("[]\n", encoding="utf-8")
    (tmp_path / "characters.json").write_text("[]\n", encoding="utf-8")
    client = FakeClient()
    writer = LoreWriter(tmp_path, client=client)

    result = asyncio.run(writer.chat("继续故事"))
    assert isinstance(result, ChatResult)
    assert result.response == "完成"
    assert len(result.session_id) == 32

    session = writer.open_chat(result.session_id)
    assert isinstance(session, ChatSession)
    assert session.messages[-1] == {"role": "assistant", "content": "完成"}
    assert asyncio.run(session.reply("再继续")) == "完成"
    assert len(session.messages) == 4
