from __future__ import annotations

import asyncio
import json

import pytest

from lorewriter.chat import LoreChatApp, build_chat_system_prompt, build_continuation_request, load_lore_state
from lorewriter.chat_cli import build_parser, main
from lorewriter.llm import ChatTurn, ToolCall
from lorewriter.models import LoreEntry, LoreState


def _sample_state() -> LoreState:
    return LoreState(
        worldbook=[
            LoreEntry(
                "world-1", "雾港", "常年多雾的港口城。", ["地点"], {"source": "港口详细出处"},
                summary="一座港口城。",
            ),
            LoreEntry("overview", "世界观总览", "群岛世界的各城由航线连接。", ["背景"]),
        ],
        characters=[
            LoreEntry(
                "char-1", "林默", "寡言谨慎，习惯先观察再行动。", ["主角"],
                summary="谨慎的观察者。", isRoleplayable=True,
            ),
            LoreEntry(
                "char-2", "船长", "说话直截了当，始终保护船员。", ["同伴"],
                summary="保护船员的船长。", isRoleplayable=False,
            ),
        ],
    )


def test_load_lore_state_reads_existing_json_without_modifying_files(tmp_path) -> None:
    worldbook = [{"id": "world-1", "name": "雾港", "content": "常年多雾。"}]
    characters = [{"id": "char-1", "name": "林默", "content": "寡言。"}]
    (tmp_path / "worldbook.json").write_text(json.dumps(worldbook), encoding="utf-8")
    (tmp_path / "characters.json").write_text(json.dumps(characters), encoding="utf-8")

    state = load_lore_state(tmp_path)

    assert state.worldbook[0].name == "雾港"
    assert state.characters[0].name == "林默"
    assert state.worldbook[0].summary == ""
    assert state.characters[0].summary == ""
    assert state.characters[0].isRoleplayable is False
    assert json.loads((tmp_path / "worldbook.json").read_text(encoding="utf-8")) == worldbook
    assert json.loads((tmp_path / "characters.json").read_text(encoding="utf-8")) == characters
    assert not (tmp_path / "progress.json").exists()


def test_chat_system_prompt_selects_continuation_fanfiction_or_cosplay() -> None:
    state = _sample_state()

    continuation = build_chat_system_prompt(state, "continuation")
    rewrite = build_chat_system_prompt(state, "rewrite")
    cosplay = build_chat_system_prompt(state, "cosplay", state.characters[0])

    assert "忠实于已知原作设定" in continuation
    assert "自行推演可信的后续剧情" in continuation
    assert "自主构思合理的剧情发展" in rewrite
    assert "林默" in cosplay and "沉浸式角色扮演" in cosplay
    for prompt in (continuation, rewrite, cosplay):
        assert "## 世界书" in prompt and "## 角色卡" in prompt
        assert "```json" not in prompt and '"worldbook":' not in prompt
        for entry in (*state.worldbook, *state.characters):
            assert entry.name in prompt and entry.id in prompt
            assert entry.content in prompt
            if entry.summary:
                assert entry.summary in prompt
            assert all(tag in prompt for tag in entry.tags)
        assert state.worldbook[0].metadata["source"] in prompt
        assert "isRoleplayable）：true" in prompt and "isRoleplayable）：false" in prompt


def test_build_continuation_request_uses_selected_scope_and_writing_brief() -> None:
    request = build_continuation_request(
        "林默推开门。",
        "paragraph",
        goal="发现门后有人。",
        conflict="来者身份不明。",
        target_words=800,
        additional_instructions="保持克制的叙述。",
    )

    assert "小说创作，不是角色扮演" in request
    assert "【上文内容（续写范围：最近一段）】" in request
    assert "林默推开门。" in request
    assert "发现门后有人。" in request
    assert "来者身份不明。" in request
    assert "保持克制的叙述。" in request
    assert "约 800 字" in request


@pytest.mark.parametrize("scope", ["unknown", ""])
def test_build_continuation_request_rejects_unknown_scope(scope: str) -> None:
    with pytest.raises(ValueError, match="scope"):
        build_continuation_request("上文", scope)


def test_cosplay_requires_selected_character_card() -> None:
    with pytest.raises(ValueError, match="requires a character card"):
        build_chat_system_prompt(_sample_state(), "cosplay")


def test_cosplay_rejects_characters_without_enough_depiction() -> None:
    state = _sample_state()
    with pytest.raises(ValueError, match="isRoleplayable=true"):
        build_chat_system_prompt(state, "cosplay", state.characters[1])


@pytest.mark.parametrize("focus", ["#message", "#nickname", "#mode", "#send"])
def test_tui_ctrl_c_exits_from_focused_controls(focus) -> None:
    class UnusedClient:
        async def complete(self, messages, tools, on_text):
            raise AssertionError("quitting must not reach the model")

    async def exercise() -> None:
        app = LoreChatApp(_sample_state(), UnusedClient())
        async with app.run_test() as pilot:
            app.query_one(focus).focus()
            await pilot.pause()
            if focus == "#mode":
                await pilot.press("enter")
            await pilot.press("ctrl+c")
            await pilot.pause()
            assert not app.is_running

    asyncio.run(exercise())


@pytest.mark.parametrize("submit", ["enter", "button"])
def test_tui_ctrl_c_cancels_pending_response_and_exits(submit) -> None:
    async def exercise() -> None:
        started = asyncio.Event()
        release = asyncio.Event()
        cancelled = asyncio.Event()

        class BlockingClient:
            async def complete(self, messages, tools, on_text):
                on_text("正在生成回复")
                started.set()
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    cancelled.set()
                    raise
                return ChatTurn("已完成", [])

        app = LoreChatApp(_sample_state(), BlockingClient())
        try:
            async with app.run_test() as pilot:
                app.query_one("#message").value = "继续故事"
                if submit == "enter":
                    await asyncio.wait_for(pilot.press("enter"), timeout=2)
                else:
                    assert await asyncio.wait_for(pilot.click("#send"), timeout=2)
                await asyncio.wait_for(started.wait(), timeout=2)
                await asyncio.wait_for(pilot.press("ctrl+c"), timeout=2)
                await asyncio.wait_for(pilot.pause(), timeout=2)
                assert not app.is_running
            await asyncio.wait_for(cancelled.wait(), timeout=2)
            assert app.messages == []
        finally:
            release.set()

    asyncio.run(exercise())


@pytest.mark.parametrize("has_roleplayable_card", [True, False])
def test_tui_cosplay_only_selects_roleplayable_cards(has_roleplayable_card) -> None:
    from textual.widgets import Select, Static

    state = _sample_state()
    state.characters.reverse()
    state.characters[1].isRoleplayable = has_roleplayable_card

    class UnusedClient:
        async def complete(self, messages, tools, on_text):
            raise AssertionError("a missing Cosplay target must not reach the model")

    async def exercise() -> None:
        app = LoreChatApp(state, UnusedClient())
        async with app.run_test() as pilot:
            app.query_one("#mode", Select).value = "cosplay"
            await pilot.pause()
            selector = app.query_one("#character", Select)
            if has_roleplayable_card:
                assert selector.value == "char-1"
                assert selector.disabled is False
            else:
                assert selector.value is Select.BLANK
                assert selector.disabled is True
                await app.send_message("你是谁？")
                assert app.messages == []
                assert "可扮演角色卡" in str(app.query_one("#status", Static).render())

    asyncio.run(exercise())


@pytest.mark.parametrize("load_mode", ["full", "lazy"])
def test_tui_sends_selected_mode_lore_and_response(load_mode) -> None:
    state = _sample_state()
    recorded: list[dict[str, object]] = []

    class FakeClient:
        async def complete(self, messages, tools, on_text):
            recorded.extend(messages)
            assert [tool["function"]["name"] for tool in tools] == (
                ["read_lore"] if load_mode == "lazy" else []
            )
            on_text("我先观察四周。")
            return ChatTurn(content="我先观察四周。", tool_calls=[])

    async def exercise() -> None:
        app = LoreChatApp(state, FakeClient(), load_mode=load_mode)
        async with app.run_test() as pilot:
            app.query_one("#mode").value = "cosplay"
            app.query_one("#nickname").value = " 船长 "
            app.query_one("#message").value = "你是谁？"
            await pilot.press("enter")
            await pilot.pause()
            assert app.messages == [
                {"role": "user", "content": "你是谁？"},
                {"role": "assistant", "content": "我先观察四周。"},
            ]
            assert "沉浸式角色扮演" in recorded[0]["content"]
            prompt = recorded[0]["content"]
            assert "称呼：船长" in prompt
            assert "匹配用户角色卡：船长（ID：char-2）" in prompt
            assert state.characters[1].content in prompt

    asyncio.run(exercise())


@pytest.mark.parametrize("mode", ["continuation", "rewrite", "cosplay"])
def test_lazy_prompt_includes_only_overview_directories_and_current_cosplay_card(mode) -> None:
    state = _sample_state()
    prompt = build_chat_system_prompt(state, mode, state.characters[0], load_mode="lazy")
    assert state.worldbook[1].content in prompt
    world_directory = prompt.split("## 世界书目录", 1)[1].split("\n## ", 1)[0]
    for entry in state.worldbook:
        assert entry.name in world_directory and entry.id in world_directory
        assert all(tag in world_directory for tag in entry.tags)
        if entry.summary:
            assert entry.summary in world_directory
        assert entry.content not in world_directory
    character_directory = prompt.split("## 角色卡目录", 1)[1]
    assert state.characters[1].name in character_directory
    assert state.characters[1].id in character_directory
    assert all(tag in character_directory for tag in state.characters[1].tags)
    assert state.characters[1].summary in character_directory
    assert "isRoleplayable）：false" in character_directory
    if mode == "cosplay":
        assert "## 当前扮演角色" in prompt
        assert state.characters[0].content in prompt
        assert state.characters[0].id not in character_directory
    else:
        assert state.characters[0].content not in prompt
        assert state.characters[0].name in character_directory
        assert state.characters[0].id in character_directory
    assert "```json" not in prompt and '"content":' not in prompt
    assert state.worldbook[0].content not in prompt
    assert state.worldbook[0].metadata["source"] not in prompt
    assert state.characters[1].content not in prompt
    assert "回答前" in prompt and "read_lore(kind, entry_id)" in prompt


@pytest.mark.parametrize("mode", ["continuation", "rewrite", "cosplay"])
@pytest.mark.parametrize("load_mode", ["full", "lazy"])
def test_prompt_matches_user_identity_and_preloads_complete_card(mode, load_mode) -> None:
    state = _sample_state()
    user_card = state.characters[1]
    user_card.metadata = {"背景": "用户船长曾带领船员穿越迷雾。"}

    prompt = build_chat_system_prompt(
        state, mode, state.characters[0], load_mode=load_mode, user_identity=" 船长\n"
    )

    assert "称呼：船长" in prompt
    assert "匹配用户角色卡：船长（ID：char-2）" in prompt
    assert user_card.content in prompt
    assert user_card.metadata["背景"] in prompt
    assert "isRoleplayable）：false" in prompt
    if load_mode == "lazy":
        user_section = prompt.split("## 用户身份角色卡", 1)[1].split("\n## ", 1)[0]
        assert user_card.content in user_section
        assert user_card.summary in user_section
        assert all(tag in user_section for tag in user_card.tags)
        directory = prompt.split("## 角色卡目录", 1)[1]
        assert user_card.id not in directory
        assert state.worldbook[0].content not in prompt
        assert (state.characters[0].content in prompt) == (mode == "cosplay")


@pytest.mark.parametrize("load_mode", ["full", "lazy"])
@pytest.mark.parametrize("user_identity", ["陌生读者", "船", "船长的同伴", "  "])
def test_unmatched_user_identity_does_not_invent_a_character(load_mode, user_identity) -> None:
    state = _sample_state()

    prompt = build_chat_system_prompt(
        state, "continuation", load_mode=load_mode, user_identity=user_identity
    )

    assert f"称呼：{user_identity.strip() or '读者'}" in prompt
    assert "未匹配到已加载角色卡" in prompt
    assert "## 用户身份角色卡" not in prompt
    if load_mode == "lazy":
        assert all(entry.content not in prompt for entry in state.characters)


def test_lazy_user_and_ai_sharing_a_character_preloads_it_only_once() -> None:
    state = _sample_state()
    card = state.characters[0]

    prompt = build_chat_system_prompt(
        state, "cosplay", card, load_mode="lazy", user_identity=card.name
    )

    assert "匹配用户角色卡：林默（ID：char-1）" in prompt
    assert prompt.count(card.content) == 1
    assert card.id not in prompt.split("## 角色卡目录", 1)[1]
    assert state.characters[1].content not in prompt


def test_lazy_overview_can_be_tagged_and_missing_overview_is_not_invented() -> None:
    state = _sample_state()
    state.worldbook[1].name = "群岛背景"
    state.worldbook[1].tags = ["世界观总览"]
    tagged = build_chat_system_prompt(state, "rewrite", load_mode="lazy")
    assert state.worldbook[1].name in tagged and state.worldbook[1].content in tagged

    state.worldbook.pop()
    missing = build_chat_system_prompt(state, "rewrite", load_mode="lazy")
    assert "（源文件未提供世界观总览）" in missing
    assert state.worldbook[0].content not in missing


def test_lazy_tui_reads_parallel_and_followup_tools_and_reuses_results() -> None:
    state = _sample_state()
    original = state.to_dict()
    requests = []

    class FakeClient:
        async def complete(self, messages, tools, on_text):
            requests.append(messages)
            assert [tool["function"]["name"] for tool in tools] == ["read_lore"]
            if len(requests) == 1:
                assert state.worldbook[0].content not in messages[0]["content"]
                assert state.characters[1].content not in messages[0]["content"]
                return ChatTurn("", [
                    ToolCall("port", "read_lore", '{"kind":"worldbook","entry_id":"world-1"}'),
                    ToolCall("captain", "read_lore", '{"kind":"characters","entry_id":"char-2"}'),
                ])
            if len(requests) == 2:
                results = {m["tool_call_id"]: m["content"]
                           for m in messages if m["role"] == "tool"}
                assert set(results) == {"port", "captain"}
                assert "查询成功：世界书" in results["port"]
                assert state.worldbook[0].name in results["port"]
                assert state.worldbook[0].id in results["port"]
                assert state.worldbook[0].content in results["port"]
                assert state.worldbook[0].metadata["source"] in results["port"]
                assert "查询成功：角色卡" in results["captain"]
                assert state.characters[1].name in results["captain"]
                assert state.characters[1].content in results["captain"]
                assert all('"content":' not in text and "```json" not in text
                           for text in results.values())
                assert messages[2]["tool_calls"][0]["id"] == "port"
                return ChatTurn("", [
                    ToolCall("hero", "read_lore", '{"kind":"characters","entry_id":"char-1"}')
                ])
            if len(requests) == 3:
                assert state.characters[0].id in messages[-1]["content"]
                assert state.characters[0].content in messages[-1]["content"]
                on_text("林默在雾港听见船长招呼船员。")
                return ChatTurn("林默在雾港听见船长招呼船员。", [])
            assert len([m for m in messages if m["role"] == "tool"]) == 3
            assert messages[-2]["content"] == "林默在雾港听见船长招呼船员。"
            assert messages[-1] == {"role": "user", "content": "继续"}
            return ChatTurn("他先观察四周，再向码头走去。", [])

    async def exercise() -> None:
        app = LoreChatApp(state, FakeClient())
        async with app.run_test() as pilot:
            app.query_one("#load-mode").value = "lazy"
            await pilot.pause()
            await app.send_message("续写林默在雾港与船长碰面。")
            await app.send_message("继续")
            assert app.messages[-1]["content"] == "他先观察四周，再向码头走去。"
            assert not app.query_one("#send").disabled
            assert len(requests) == 4
            assert state.to_dict() == original

    asyncio.run(exercise())


@pytest.mark.parametrize(("name", "arguments"), [
    ("read_lore", "{"),
    ("read_lore", "[]"),
    ("read_lore", '{"kind":"worldbook"}'),
    ("read_lore", '{"kind":"invalid","entry_id":"world-1"}'),
    ("read_lore", '{"kind":"worldbook","entry_id":"missing"}'),
    ("read_lore", '{"kind":"worldbook","entry_id":[]}'),
    ("delete_lore_entry", '{"kind":"worldbook","entry_id":"world-1"}'),
])
def test_lazy_tool_errors_are_returned_to_model_without_mutating_lore(name, arguments) -> None:
    state = _sample_state()
    original = state.to_dict()
    calls = 0

    class FakeClient:
        async def complete(self, messages, tools, on_text):
            nonlocal calls
            calls += 1
            if calls == 1:
                return ChatTurn("", [ToolCall("bad", name, arguments)])
            assert messages[-1]["role"] == "tool"
            assert messages[-1]["tool_call_id"] == "bad"
            assert messages[-1]["content"].startswith("查询失败：")
            assert len(messages[-1]["content"]) > len("查询失败：")
            return ChatTurn("无法读取所需条目，不编造设定。", [])

    async def exercise() -> None:
        app = LoreChatApp(state, FakeClient(), load_mode="lazy")
        async with app.run_test():
            await app.send_message("查看设定")
            assert app.messages[-1]["content"] == "无法读取所需条目，不编造设定。"
            assert calls == 2
            assert state.to_dict() == original

    asyncio.run(exercise())


def test_failed_lazy_turn_discards_partial_tools_and_can_retry() -> None:
    requests = []

    class FakeClient:
        async def complete(self, messages, tools, on_text):
            requests.append(messages)
            if len(requests) == 1:
                return ChatTurn("准备好了。", [])
            if len(requests) == 2:
                return ChatTurn("", [
                    ToolCall("port", "read_lore", '{"kind":"worldbook","entry_id":"world-1"}')
                ])
            if len(requests) == 3:
                raise ConnectionError("connection lost after tool result")
            assert [m["role"] for m in messages] == ["system", "user", "assistant", "user"]
            return ChatTurn("雾港常年多雾。", [])

    async def exercise() -> None:
        app = LoreChatApp(_sample_state(), FakeClient(), load_mode="lazy")
        async with app.run_test():
            await app.send_message("开始")
            previous = list(app.messages)
            await app.send_message("介绍雾港")
            assert app.messages == previous
            assert app.query_one("#message").value == "介绍雾港"
            assert not app.query_one("#load-mode").disabled
            await app.send_message(app.query_one("#message").value)
            assert app.messages[-1]["content"] == "雾港常年多雾。"

    asyncio.run(exercise())


def test_lazy_tool_budget_disables_tools_before_final_answer() -> None:
    offered_tools = []

    class FakeClient:
        async def complete(self, messages, tools, on_text):
            offered_tools.append(tools)
            if tools:
                return ChatTurn("", [ToolCall(
                    f"port-{len(offered_tools)}", "read_lore",
                    '{"kind":"worldbook","entry_id":"world-1"}',
                )])
            assert "查询成功：世界书" in messages[-1]["content"]
            assert "常年多雾的港口城。" in messages[-1]["content"]
            return ChatTurn("雾港常年多雾。", [])

    async def exercise() -> None:
        app = LoreChatApp(_sample_state(), FakeClient(), load_mode="lazy")
        async with app.run_test():
            await app.send_message("介绍雾港")
            assert len(offered_tools) == app.MAX_TOOL_ROUNDS + 1
            assert offered_tools[-1] == []
            assert app.messages[-1]["content"] == "雾港常年多雾。"

    asyncio.run(exercise())


@pytest.mark.parametrize("load_mode", ["full", "lazy"])
def test_chat_cli_uses_load_mode_and_saves_turn(tmp_path, monkeypatch, load_mode) -> None:
    import lorewriter.chat_cli as cli
    from lorewriter.chat_history import ChatHistoryStore

    offered_tools = []

    class FakeClient:
        async def complete(self, messages, tools, on_text):
            offered_tools.extend(tool["function"]["name"] for tool in tools)
            return ChatTurn("雾港的故事开始了。", [])

    def run(app):
        async def exercise():
            async with app.run_test():
                await app.send_message("开始故事")
        asyncio.run(exercise())

    monkeypatch.setattr(cli, "OpenAIChatClient", lambda *args: FakeClient())
    monkeypatch.setattr(cli.LoreChatApp, "run", run)
    result = main([
        "--lore-dir", str(tmp_path), "--api-key", "test-key", "--load-mode", load_mode,
    ])
    assert result == 0
    assert offered_tools == (["read_lore"] if load_mode == "lazy" else [])
    saved = ChatHistoryStore(tmp_path / "chat-history").load()
    assert saved.load_mode == load_mode
    assert saved.messages == [
        {"role": "user", "content": "开始故事"},
        {"role": "assistant", "content": "雾港的故事开始了。"},
    ]


def test_chat_cli_rejects_unknown_load_mode() -> None:
    with pytest.raises(SystemExit) as error:
        build_parser().parse_args(["--load-mode", "partial"])
    assert error.value.code == 2


def test_full_lore_formatting_preserves_multiline_text_and_nested_metadata() -> None:
    state = _sample_state()
    entry = state.worldbook[0]
    entry.content = '第一行：“雾”\n第二行：保留 {暗号} 与反斜杠 \\。'
    entry.metadata = {
        "证据": [{"章节": 3, "备注": "甲\n乙"}],
        "已核实": True,
        "待确认": None,
        "空项": [],
    }

    prompt = build_chat_system_prompt(state, "continuation")

    assert entry.content in prompt
    assert "附加信息：" in prompt
    for label in ("证据", "章节", "备注", "已核实", "待确认", "空项"):
        assert f"{label}：" in prompt
    assert "甲" in prompt and "乙" in prompt
    assert "True" in prompt and "（无）" in prompt and "（空）" in prompt
    assert f"更新时间：{entry.updated_at}" in prompt
    assert '"证据":' not in prompt and "\\n" not in prompt


@pytest.mark.parametrize("load_mode", ["full", "lazy"])
def test_empty_lore_is_formatted_without_raw_json_containers(load_mode) -> None:
    prompt = build_chat_system_prompt(LoreState(), "rewrite", load_mode=load_mode)

    assert "（无条目）" in prompt
    assert "[]" not in prompt and "{}" not in prompt and "```json" not in prompt
