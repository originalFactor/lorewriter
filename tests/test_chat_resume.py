from __future__ import annotations

import asyncio
import json

import pytest
from textual.widgets import RichLog, Select, Static

from lorewriter.chat import LoreChatApp, LoreChatSession
from lorewriter.chat_cli import main
from lorewriter.chat_history import ChatHistoryStore, ChatRecord
from lorewriter.llm import ChatTurn, ToolCall
from lorewriter.models import LoreEntry, LoreState


def _state() -> LoreState:
    return LoreState(
        worldbook=[LoreEntry("overview", "世界观总览", "群岛由航线连接。")],
        characters=[LoreEntry("hero", "林默", "谨慎的观察者。", isRoleplayable=True)],
    )


@pytest.mark.parametrize("latest", [True, False])
def test_cli_lists_and_resumes_full_tool_context_and_settings(tmp_path, monkeypatch, capsys, latest):
    import lorewriter.chat_cli as cli

    state = _state()
    for name, entries in (("worldbook", state.worldbook), ("characters", state.characters)):
        (tmp_path / f"{name}.json").write_text(
            json.dumps([entry.to_dict() for entry in entries], ensure_ascii=False), encoding="utf-8"
        )
    source_files = {path: path.read_bytes() for path in tmp_path.glob("*.json")}
    requests = []
    completed = []
    runs = 0

    class Client:
        async def complete(self, messages, tools, on_text):
            requests.append(messages)
            if len(requests) == 1:
                return ChatTurn("查阅设定。", [
                    ToolCall("lookup", "read_lore", '{"kind":"characters","entry_id":"hero"}')
                ])
            if len(requests) == 2:
                return ChatTurn("林默先观察四周。", [])
            return ChatTurn("然后走向码头。", [])

    def run(app):
        nonlocal runs
        runs += 1

        async def exercise():
            async with app.run_test() as pilot:
                if runs == 1:
                    app.query_one("#mode", Select).value = "cosplay"
                    app.query_one("#nickname").value = "船长"
                    await pilot.pause()
                    await app.send_message("从雾港开始")
                    completed.extend(app.messages)
                else:
                    assert app.messages == completed
                    assert app.query_one("#mode", Select).value == "cosplay"
                    assert app.query_one("#character", Select).value == "hero"
                    assert app.query_one("#load-mode", Select).value == "lazy"
                    assert app.query_one("#nickname").value == "船长"
                    assert "已恢复" in str(app.query_one("#status", Static).render())
                    history = "\n".join(line.text for line in app.query_one("#chat", RichLog).lines)
                    assert "从雾港开始" in history
                    assert "林默先观察四周。" in history
                    await app.send_message("继续")
                await pilot.press("ctrl+c")
                assert not app.is_running
        asyncio.run(exercise())

    monkeypatch.setattr(cli, "OpenAIChatClient", lambda *args: Client())
    monkeypatch.setattr(cli.LoreChatApp, "run", run)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    common = ["--lore-dir", str(tmp_path)]
    assert main([*common, "--api-key", "secret-test-key", "--load-mode", "lazy"]) == 0
    store = ChatHistoryStore(tmp_path / "chat-history")
    first = store.load()
    assert main([*common, "--list-chats"]) == 0
    listing = capsys.readouterr().out
    assert first.id in listing and "从雾港开始" in listing
    resume = ["--resume"] if latest else ["--resume", first.id]
    assert main([*common, "--api-key", "secret-test-key", *resume]) == 0
    assert requests[-1][1:-1] == completed
    assert requests[-1][-1] == {"role": "user", "content": "继续"}
    assert "称呼：船长" in requests[-1][0]["content"]
    saved = store.load(first.id)
    assert saved.messages[-1] == {"role": "assistant", "content": "然后走向码头。"}
    assert [record.id for record in store.list_sessions()] == [first.id]
    assert all(path.read_bytes() == content for path, content in source_files.items())
    assert "secret-test-key" not in (store.root / f"{first.id}.json").read_text(encoding="utf-8")


def test_cli_explicit_load_mode_overrides_resumed_mode(tmp_path, monkeypatch):
    import lorewriter.chat_cli as cli

    store = ChatHistoryStore(tmp_path / "chat-history")
    record = ChatRecord(mode="rewrite", load_mode="lazy", nickname="船长", messages=[
        {"role": "user", "content": "开始"}, {"role": "assistant", "content": "准备好了。"}
    ])
    store.save(record)

    class Client:
        async def complete(self, messages, tools, on_text):
            assert tools == []
            assert "创作同人故事" in messages[0]["content"]
            return ChatTurn("继续同人。", [])

    def run(app):
        async def exercise():
            async with app.run_test():
                assert app.query_one("#load-mode", Select).value == "full"
                await app.send_message("继续")
        asyncio.run(exercise())

    monkeypatch.setattr(cli, "OpenAIChatClient", lambda *args: Client())
    monkeypatch.setattr(cli.LoreChatApp, "run", run)
    assert main(["--lore-dir", str(tmp_path), "--api-key", "key", "--resume", "--load-mode", "full"]) == 0
    saved = store.load(record.id)
    assert saved.load_mode == "full"
    assert saved.messages[-1]["content"] == "继续同人。"


def test_tui_new_chat_keeps_old_history_and_resets_model_context(tmp_path):
    requests = []
    store = ChatHistoryStore(tmp_path / "chat-history")

    class Client:
        async def complete(self, messages, tools, on_text):
            requests.append(messages)
            return ChatTurn(f"回复{len(requests)}", [])

    async def exercise():
        app = LoreChatApp(_state(), Client(), history_store=store)
        async with app.run_test() as pilot:
            await app.send_message("旧故事")
            old_id = app.session.record.id
            old_messages = list(app.messages)
            await pilot.press("ctrl+l")
            assert app.messages == []
            assert app.session.record.id != old_id
            await app.send_message("新故事")
            assert requests[-1][1:] == [{"role": "user", "content": "新故事"}]
            assert store.load(old_id).messages == old_messages
            assert {record.title for record in store.list_sessions()} == {"旧故事", "新故事"}
    asyncio.run(exercise())


def test_save_failure_keeps_response_and_retries_without_resending(tmp_path, monkeypatch):
    store = ChatHistoryStore(tmp_path / "chat-history")
    calls = 0

    class Client:
        async def complete(self, messages, tools, on_text):
            nonlocal calls
            calls += 1
            return ChatTurn("已生成的回复", [])

    def fail_save(record):
        raise PermissionError("history directory is read-only")

    async def exercise():
        app = LoreChatApp(_state(), Client(), history_store=store)
        async with app.run_test() as pilot:
            old_id = app.session.record.id
            with monkeypatch.context() as patch:
                patch.setattr(store, "save", fail_save)
                await app.send_message("继续故事")
                assert app.messages[-1]["content"] == "已生成的回复"
                assert app.query_one("#message").value == ""
                assert "历史保存失败" in str(app.query_one("#status", Static).render())
                await pilot.press("ctrl+l")
                assert app.session.record.id == old_id
                assert app.messages[-1]["content"] == "已生成的回复"
            await pilot.press("ctrl+l")
            assert app.session.record.id != old_id
            assert store.load(old_id).messages[-1]["content"] == "已生成的回复"
            assert calls == 1
    asyncio.run(exercise())


def test_failed_and_cancelled_turns_leave_saved_context_intact(tmp_path):
    store = ChatHistoryStore(tmp_path / "chat-history")

    async def exercise():
        started = asyncio.Event()
        release = asyncio.Event()
        cancelled = asyncio.Event()
        calls = 0

        class Client:
            async def complete(self, messages, tools, on_text):
                nonlocal calls
                calls += 1
                if calls == 1:
                    return ChatTurn("已保存的回复", [])
                if calls == 2:
                    raise ConnectionError("connection lost")
                on_text("尚未完成")
                started.set()
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    cancelled.set()
                    raise
                return ChatTurn("完成", [])

        app = LoreChatApp(_state(), Client(), history_store=store)
        try:
            async with app.run_test() as pilot:
                await app.send_message("第一轮")
                saved = list(app.messages)
                session_id = app.session.record.id
                await app.send_message("失败的一轮")
                assert app.messages == saved
                assert store.load(session_id).messages == saved
                app.query_one("#message").value = "中断的一轮"
                await asyncio.wait_for(pilot.press("enter"), timeout=2)
                await asyncio.wait_for(started.wait(), timeout=2)
                await pilot.press("ctrl+l")
                assert app.session.record.id == session_id
                await asyncio.wait_for(pilot.press("ctrl+c"), timeout=2)
            await asyncio.wait_for(cancelled.wait(), timeout=2)
            assert store.load(session_id).messages == saved
        finally:
            release.set()
    asyncio.run(exercise())


@pytest.mark.parametrize("session_id", [None, "../escape", "0" * 32])
def test_cli_resume_errors_are_actionable(tmp_path, capsys, session_id):
    resume = ["--resume"] if session_id is None else ["--resume", session_id]
    assert main(["--lore-dir", str(tmp_path), "--api-key", "key", *resume]) == 2
    assert "cannot resume chat:" in capsys.readouterr().err
    assert not (tmp_path / "chat-history").exists()


def test_cli_empty_history_listing_needs_no_key_and_writes_nothing(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    assert main(["--lore-dir", str(tmp_path), "--list-chats"]) == 0
    assert "No saved chats" in capsys.readouterr().out
    assert not (tmp_path / "chat-history").exists()


def test_resuming_missing_cosplay_character_never_substitutes_another():
    record = ChatRecord(mode="cosplay", character_id="removed", messages=[
        {"role": "user", "content": "你是谁？"}, {"role": "assistant", "content": "旧角色。"}
    ])
    with pytest.raises(ValueError, match="saved Cosplay character"):
        LoreChatSession(_state(), object(), record=record)
