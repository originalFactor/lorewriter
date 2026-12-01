from __future__ import annotations

import asyncio
import base64
import json
from functools import partial

import pytest

from lorewriter.acp import AcpAgent, COMMIT, MAX_LINE, REQUEST_PREFIX, UPLOAD_PREFIX, RpcError
from lorewriter.llm import ChatTurn
from lorewriter.sdk import LoreWriter


class Client:
    def __init__(self):
        self.calls = []
        self.failure = None
        self.entered = None

    async def complete(self, messages, tools, on_text):
        self.calls.append(messages.copy())
        if self.entered is not None:
            self.entered.set()
            await asyncio.Future()
        if self.failure:
            raise self.failure
        on_text("灰门之后，故事继续。")
        return ChatTurn("灰门之后，故事继续。", [])


def request(**changes):
    value = {
        "version": 1, "action": "chat", "novelId": "book", "title": "灰门",
        "nickname": "读者", "instruction": "忠于原文", "message": "介绍世界",
        "mode": "continuation", "loadMode": "full", "sourceText": "第一章\n灰门出现。",
        "worldbook": [{"id": "world", "name": "灰门", "summary": "入口", "content": "古城入口"}],
        "characters": [{"id": "char", "name": "守门人", "summary": "守门人", "content": "沉默的守卫", "isRoleplayable": True}],
        "progress": None, "chatHistory": {}, "historyId": None, "characterId": None,
    }
    value.update(changes)
    return REQUEST_PREFIX + json.dumps(value, ensure_ascii=False)


def make_agent(client, events=None):
    return AcpAgent((events if events is not None else []).append,
                    writer_factory=partial(LoreWriter, client=client))


async def create(agent, path):
    await agent.dispatch("initialize", {"protocolVersion": 1})
    result = await agent.dispatch("session/new", {"cwd": str(path), "mcpServers": []})
    return result["sessionId"]


async def prompt(agent, session_id, text):
    return await agent.dispatch("session/prompt", {"sessionId": session_id, "prompt": [{"type": "text", "text": text}]})


@pytest.mark.parametrize("mode,character", [("continuation", None), ("fanfic", None), ("cosplay", "char")])
@pytest.mark.parametrize("load_mode", ["full", "lazy"])
def test_chat_modes_and_sdk_history_survive_worker_recreation(tmp_path, mode, character, load_mode):
    async def scenario():
        client = Client()
        agent = make_agent(client)
        session_id = await create(agent, tmp_path)
        try:
            await prompt(agent, session_id, request(mode=mode, characterId=character, loadMode=load_mode))
            history_id = agent.sessions[session_id].state["chatId"]
        finally:
            await agent.close()
        events = []
        resumed = make_agent(client, events)
        await resumed.dispatch("initialize", {"protocolVersion": 1})
        try:
            calls_before_load = len(client.calls)
            await resumed.dispatch("session/load", {"cwd": str(tmp_path), "sessionId": session_id})
            assert len(client.calls) == calls_before_load
            assert any("灰门之后" in event["params"]["update"]["content"]["text"] for event in events)
            await prompt(resumed, session_id, "接着写")
            assert resumed.sessions[session_id].state["chatId"] == history_id
            history = json.loads((tmp_path / ".lorewriter-messenger" / session_id / "sdk" / "chat-history" / f"{history_id}.json").read_text(encoding="utf-8"))
            assert history["mode"] == ("rewrite" if mode == "fanfic" else mode)
            assert history["load_mode"] == load_mode
            assert len(history["messages"]) >= 4
        finally:
            await resumed.close()
    asyncio.run(scenario())


@pytest.mark.parametrize("mode,character", [("continuation", None), ("fanfic", None), ("cosplay", "char")])
def test_extraction_uses_real_sdk_and_emits_bound_snapshot(tmp_path, mode, character):
    async def scenario():
        client, events = Client(), []
        agent = make_agent(client, events)
        session_id = await create(agent, tmp_path)
        try:
            await prompt(agent, session_id, request(action="extract", mode=mode, characterId=character))
            output = "".join(event["params"]["update"]["content"]["text"] for event in events)
            snapshot = json.loads(output.split("```lorewriter-output\n")[1].removesuffix("\n```"))
            assert snapshot["novelId"] == "book"
            assert snapshot["worldbook"][0]["content"] == "古城入口"
            assert snapshot["progress"]["completed_chapters"] == [1]
            assert agent.sessions[session_id].state["status"] == "ready"
        finally:
            await agent.close()
    asyncio.run(scenario())


def test_large_unicode_upload_survives_each_worker_exit_without_paid_replay(tmp_path):
    async def scenario():
        client = Client()
        agent = make_agent(client)
        session_id = await create(agent, tmp_path)
        payload = request(sourceText="灰门🙂\n" * 40_000).encode("utf-8")
        chunks = [payload[start:start + 49152] for start in range(0, len(payload), 49152)]
        for index, chunk in enumerate(chunks):
            text = UPLOAD_PREFIX + json.dumps({"index": index, "total": len(chunks), "data": base64.b64encode(chunk).decode()})
            assert len(json.dumps({"prompt": [{"type": "text", "text": text}]}).encode()) < MAX_LINE
            await prompt(agent, session_id, text)
            assert not client.calls
            await agent.close()
            agent = make_agent(client)
            await agent.dispatch("initialize", {"protocolVersion": 1})
            await agent.dispatch("session/load", {"cwd": str(tmp_path), "sessionId": session_id})
        try:
            await prompt(agent, session_id, COMMIT)
            assert len(client.calls) == 1
            assert (agent.sessions[session_id].path / "request.txt").read_text(encoding="utf-8") == payload.decode()
            with pytest.raises(RpcError):
                await prompt(agent, session_id, COMMIT)
            assert len(client.calls) == 1
        finally:
            await agent.close()
    asyncio.run(scenario())


def test_upload_rejects_order_duplicates_and_incomplete_commit(tmp_path):
    async def scenario():
        client = Client()
        agent = make_agent(client)
        session_id = await create(agent, tmp_path)
        def chunk(index):
            return UPLOAD_PREFIX + json.dumps({"index": index, "total": 2, "data": "YQ=="})
        try:
            with pytest.raises(RpcError):
                await prompt(agent, session_id, chunk(1))
            await prompt(agent, session_id, chunk(0))
            with pytest.raises(RpcError):
                await prompt(agent, session_id, chunk(0))
            with pytest.raises(RpcError):
                await prompt(agent, session_id, COMMIT)
            assert not client.calls
        finally:
            await agent.close()
    asyncio.run(scenario())


def test_provider_error_exposes_detail_redacts_credentials_and_blocks_replay(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "private-api-value")
    async def scenario():
        client = Client()
        client.failure = RuntimeError("HTTP 401: invalid credentials private-api-value")
        agent = make_agent(client)
        session_id = await create(agent, tmp_path)
        try:
            with pytest.raises(RpcError) as raised:
                await prompt(agent, session_id, request())
            assert "401" in raised.value.message
            assert "invalid credentials" in raised.value.message
            assert "private-api-value" not in raised.value.message
            with pytest.raises(RpcError):
                await prompt(agent, session_id, "继续")
            assert len(client.calls) == 1
        finally:
            await agent.close()
        resumed = make_agent(client)
        await resumed.dispatch("initialize", {"protocolVersion": 1})
        try:
            with pytest.raises(RpcError):
                await resumed.dispatch("session/load", {"cwd": str(tmp_path), "sessionId": session_id})
            assert len(client.calls) == 1
        finally:
            await resumed.close()
    asyncio.run(scenario())


def test_cancel_stops_exact_session_and_leaves_uncertain_turn_blocked(tmp_path):
    async def scenario():
        client = Client()
        client.entered = asyncio.Event()
        agent = make_agent(client)
        session_id = await create(agent, tmp_path)
        try:
            running = asyncio.create_task(prompt(agent, session_id, request()))
            await asyncio.wait_for(client.entered.wait(), 2)
            await agent.dispatch("session/cancel", {"sessionId": session_id})
            assert await running == {"stopReason": "cancelled"}
            assert agent.sessions[session_id].state["status"] == "blocked"
            with pytest.raises(RpcError):
                await prompt(agent, session_id, "继续")
            assert len(client.calls) == 1
        finally:
            await agent.close()
    asyncio.run(scenario())
