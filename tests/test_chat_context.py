from __future__ import annotations

import asyncio
import copy
from types import SimpleNamespace

import pytest
from openai.types.chat import ChatCompletionChunk

from lorewriter import llm
from lorewriter.chat import LoreChatApp, LoreChatSession
from lorewriter.chat_history import ChatHistoryStore, ChatRecord
from lorewriter.llm import ChatTurn, OpenAIChatClient, ToolCall
from lorewriter.models import LoreState


class ScriptedClient:
    def __init__(self, *turns):
        self.turns = iter(turns)
        self.requests = []
        self.offered_tools = []

    async def complete(self, messages, tools, on_text):
        self.requests.append(copy.deepcopy(messages))
        self.offered_tools.append(tools)
        turn = next(self.turns)
        if isinstance(turn, BaseException):
            raise turn
        on_text(turn.content)
        return turn


def history(count):
    return [
        message
        for index in range(count)
        for message in (
            {"role": "user", "content": f"问题 {index}"},
            {"role": "assistant", "content": f"回答 {index}"},
        )
    ]


@pytest.mark.parametrize("usage_location", ["tail", "with_choice", "missing"])
def test_streaming_usage_does_not_drop_text_or_tool_fragments(monkeypatch, usage_location):
    requests = []
    chunks = [
        {"choices": [{"index": 0, "delta": {"content": "查询", "tool_calls": [
            {"index": 0, "id": "lookup", "type": "function", "function": {
                "name": "read_lore", "arguments": '{"kind":"worldbook",'
            }}
        ]}}]},
        {"choices": [{"index": 0, "delta": {"content": "设定", "tool_calls": [
            {"index": 0, "function": {"arguments": '"entry_id":"port"}'}}
        ]}}]},
    ]
    usage = {"prompt_tokens": 80, "completion_tokens": 20, "total_tokens": 100}
    if usage_location == "tail":
        chunks.append({"choices": [], "usage": usage})
    elif usage_location == "with_choice":
        chunks[-1]["usage"] = usage

    async def create(**request):
        requests.append(request)

        async def stream():
            for chunk in chunks:
                yield ChatCompletionChunk(
                    id="response", created=0, model="test", object="chat.completion.chunk", **chunk
                )

        return stream()

    monkeypatch.setattr(llm, "AsyncOpenAI", lambda **kwargs: SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create))
    ))
    client = OpenAIChatClient("test-key", "test")
    output = []
    turn = asyncio.run(client.complete([{"role": "user", "content": "查阅港口"}], [], output.append))
    assert requests[0]["stream_options"] == {"include_usage": True}
    assert turn.content == "查询设定"
    assert output == ["查询", "设定"]
    assert turn.tool_calls == [ToolCall("lookup", "read_lore", '{"kind":"worldbook","entry_id":"port"}')]
    assert turn.total_tokens == (None if usage_location == "missing" else 100)


@pytest.mark.parametrize("keep_turns", [0, 1, 2])
def test_summary_keeps_whole_recent_turns_and_full_saved_transcript(tmp_path, keep_turns):
    messages = history(3)
    messages[3:4] = [
        {"role": "assistant", "content": None, "tool_calls": [{
            "id": "port", "type": "function", "function": {
                "name": "read_lore", "arguments": '{"kind":"worldbook","entry_id":"port"}'
            }
        }]},
        {"role": "tool", "tool_call_id": "port", "content": "港口暗号是青灯。"},
        {"role": "assistant", "content": "记住暗号。"},
    ]
    original = copy.deepcopy(messages)
    record = ChatRecord(messages=messages, last_total_tokens=100, summary_token_threshold=100)
    client = ScriptedClient(ChatTurn("早期事件摘要", [], 99999), ChatTurn("继续故事。", [], 55))
    store = ChatHistoryStore(tmp_path / "history")
    session = LoreChatSession(LoreState(), client, record=record, history_store=store)
    output, events = [], []

    async def exercise():
        response = await session.reply(
            "然后呢", summary_keep_turns=keep_turns,
            on_text=output.append, on_summary=lambda: events.append("summary"),
        )
        session.save()
        return response

    assert asyncio.run(exercise()) == "继续故事。"
    cut = {0: 8, 1: 6, 2: 2}[keep_turns]
    assert events == ["summary"]
    assert ("港口暗号是青灯。" in client.requests[0][-1]["content"]) == (keep_turns < 2)
    assert client.offered_tools[0] == []
    assert client.requests[1][1:] == [*original[cut:], {"role": "user", "content": "然后呢"}]
    assert record.summary in client.requests[1][0]["content"]
    assert output == ["继续故事。"]
    assert record.messages == [*original, {"role": "user", "content": "然后呢"}, {"role": "assistant", "content": "继续故事。"}]
    assert record.summarized_messages == cut
    assert record.last_total_tokens == 55
    assert record.summary_keep_turns == keep_turns
    assert store.load(record.id) == record


def test_cumulative_summary_only_adds_newly_aged_turns_and_reuses_it_after_resume(tmp_path):
    original = history(4)
    record = ChatRecord(
        messages=copy.deepcopy(original), summary="旧摘要：最早的约定。", summarized_messages=2,
        last_total_tokens=100, summary_token_threshold=100, summary_keep_turns=1,
    )
    client = ScriptedClient(ChatTurn("累计摘要：约定与新进展。", [], 500), ChatTurn("新回复。", [], 40))
    store = ChatHistoryStore(tmp_path / "history")
    session = LoreChatSession(LoreState(), client, record=record, history_store=store)
    asyncio.run(session.reply("继续"))
    summary_input = client.requests[0][-1]["content"]
    assert "旧摘要：最早的约定。" in summary_input
    assert "问题 0" not in summary_input
    assert "问题 1" in summary_input and "问题 2" in summary_input
    assert "问题 3" not in summary_input
    assert record.summarized_messages == 6
    session.save()

    resumed_client = ScriptedClient(ChatTurn("恢复后的回复。", [], 60))
    resumed = LoreChatSession(LoreState(), resumed_client, record=store.load(record.id))
    asyncio.run(resumed.reply("再继续"))
    assert len(resumed_client.requests) == 1
    assert resumed_client.requests[0][1:] == [*record.messages[6:], {"role": "user", "content": "再继续"}]
    assert "累计摘要：约定与新进展。" in resumed_client.requests[0][0]["content"]


@pytest.mark.parametrize(("threshold", "tokens", "turns", "keep"), [
    (0, 99999, 3, 1), (100, None, 3, 1), (100, 99, 3, 1), (100, 100, 1, 1),
])
def test_no_summary_without_api_threshold_and_eligible_old_turns(threshold, tokens, turns, keep):
    original = history(turns)
    record = ChatRecord(
        messages=copy.deepcopy(original), last_total_tokens=tokens,
        summary_token_threshold=threshold, summary_keep_turns=keep,
    )
    client = ScriptedClient(ChatTurn("回复", [], None))
    session = LoreChatSession(LoreState(), client, record=record)
    asyncio.run(session.reply("继续"))
    assert len(client.requests) == 1
    assert client.requests[0][1:] == [*original, {"role": "user", "content": "继续"}]
    assert record.summary == "" and record.summarized_messages == 0
    assert record.last_total_tokens is None


def test_latest_chat_request_usage_is_not_summed_with_tools_or_summary():
    client = ScriptedClient(
        ChatTurn("查询", [ToolCall("port", "read_lore", '{"kind":"worldbook","entry_id":"missing"}')], 70),
        ChatTurn("已查询", [], 80),
        ChatTurn("下一轮", [], 90),
    )
    record = ChatRecord(summary_token_threshold=100, summary_keep_turns=0)
    session = LoreChatSession(LoreState(), client, record=record)

    async def exercise():
        await session.reply("查询设定", load_mode="lazy")
        assert record.last_total_tokens == 80
        await session.reply("继续", load_mode="lazy")

    asyncio.run(exercise())
    assert len(client.requests) == 3
    assert record.summary == ""
    assert client.requests[-1][1:-1] == record.messages[:-2]


@pytest.mark.parametrize("failure_stage", ["empty_summary", "summary_tools", "summary_error", "summary_cancel", "reply_error", "reply_cancel"])
def test_failed_or_cancelled_compression_turn_is_transactional(tmp_path, failure_stage):
    record = ChatRecord(
        messages=history(3), last_total_tokens=100, summary_token_threshold=100,
        summary_keep_turns=1, summary="旧摘要", summarized_messages=2,
    )
    original = copy.deepcopy(record)
    store = ChatHistoryStore(tmp_path / "history")
    store.save(record)
    original = copy.deepcopy(record)
    saved = (store.root / f"{record.id}.json").read_bytes()
    cases = {
        "empty_summary": [ChatTurn("  ", [])],
        "summary_tools": [ChatTurn("无效", [ToolCall("bad", "read_lore", "{}")])],
        "summary_error": [ConnectionError("summary failed")],
        "summary_cancel": [asyncio.CancelledError()],
        "reply_error": [ChatTurn("新摘要", []), ConnectionError("reply failed")],
        "reply_cancel": [ChatTurn("新摘要", []), asyncio.CancelledError()],
    }
    client = ScriptedClient(*cases[failure_stage])
    session = LoreChatSession(LoreState(), client, record=record, history_store=store)
    expected = asyncio.CancelledError if failure_stage.endswith("cancel") else (RuntimeError, ConnectionError)
    with pytest.raises(expected):
        asyncio.run(session.reply("新问题", summary_keep_turns=0))
    assert record == original
    assert (store.root / f"{record.id}.json").read_bytes() == saved


def test_new_high_usage_triggers_summary_only_on_following_user_request():
    client = ScriptedClient(
        ChatTurn("第一轮回答", [], 100),
        ChatTurn("第一轮摘要", [], 999),
        ChatTurn("第二轮回答", [], 30),
    )
    record = ChatRecord(summary_token_threshold=100, summary_keep_turns=0)
    session = LoreChatSession(LoreState(), client, record=record)

    async def exercise():
        await session.reply("第一轮")
        assert len(client.requests) == 1
        await session.reply("第二轮")

    asyncio.run(exercise())
    assert len(client.requests) == 3
    assert client.requests[-1][1:] == [{"role": "user", "content": "第二轮"}]
    assert record.messages == [
        {"role": "user", "content": "第一轮"}, {"role": "assistant", "content": "第一轮回答"},
        {"role": "user", "content": "第二轮"}, {"role": "assistant", "content": "第二轮回答"},
    ]
    assert record.last_total_tokens == 30


def test_tui_context_controls_do_not_send_settings_as_messages_and_apply_next_turn():
    client = ScriptedClient(ChatTurn("新摘要", []), ChatTurn("新回复", [], 20))
    record = ChatRecord(messages=history(3), last_total_tokens=100)

    async def exercise():
        app = LoreChatApp(LoreState(), client, record=record)
        async with app.run_test() as pilot:
            threshold = app.query_one("#summary-token-threshold")
            threshold.value = "100"
            app.query_one("#summary-keep-turns").value = "1"
            threshold.focus()
            await pilot.press("enter")
            await pilot.pause()
            assert client.requests == []
            await app.send_message("继续")
            assert record.summary_token_threshold == 100
            assert record.summary_keep_turns == 1
            assert client.requests[-1][1:3] == history(3)[-2:]
            assert record.messages[-1]["content"] == "新回复"
            assert not app.query_one("#summary-token-threshold").disabled
            assert not app.query_one("#summary-keep-turns").disabled

    asyncio.run(exercise())
