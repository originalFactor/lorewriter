from __future__ import annotations

import asyncio
import base64
import hashlib
import http.client
import json
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlencode

import pytest

from lorewriter import web
from lorewriter.chat_history import ChatHistoryStore, ChatRecord
from lorewriter.llm import ChatTurn, ToolCall


KEY = "private-test-credential"
NOVEL = "第一章 雾港\r\n林默走进港口。\r\n".encode("utf-8")


class ScriptedClient:
    instances = []
    script = None

    def __init__(self, api_key, model, base_url=None):
        self.api_key = api_key
        self.model = model
        self.base_url = base_url
        self.loop = asyncio.get_running_loop()
        self.closed = False
        self.calls = []
        self.started = threading.Event()
        self.cancel_received = threading.Event()
        self.release = asyncio.Event()
        type(self).instances.append(self)

    async def complete(self, messages, tools, on_text):
        assert asyncio.get_running_loop() is self.loop
        self.calls.append(json.loads(json.dumps(messages)))
        if type(self).script is not None:
            return await type(self).script(self, messages, tools, on_text)
        if not tools:
            on_text("林默来到雾港。")
            return ChatTurn("林默来到雾港。", [])
        if messages[-1]["role"] == "tool":
            on_text("条目已保存。")
            return ChatTurn("条目已保存。", [])
        return ChatTurn("", [ToolCall("create-1", "create_lore_entry", json.dumps({"kind": "worldbook", "name": "雾港", "summary": "一座港口城。", "content": "常年多雾的港口。", "tags": ["地点"], "isRoleplayable": False}, ensure_ascii=False))])

    async def close(self):
        assert asyncio.get_running_loop() is self.loop
        self.closed = True


@pytest.fixture(autouse=True)
def fake_model(monkeypatch):
    ScriptedClient.instances = []
    ScriptedClient.script = None
    monkeypatch.setattr(web, "OpenAIChatClient", ScriptedClient)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)


class Browser:
    def __init__(self, server):
        self.server = server
        self.port = server.server_address[1]
        self.origin = f"http://127.0.0.1:{self.port}"

    def request(self, method, path, data=None, *, headers=None, raw=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        body = raw if raw is not None else json.dumps(data or {}, ensure_ascii=False).encode("utf-8") if method == "POST" else None
        request_headers = {"Origin": self.origin}
        if method == "POST":
            request_headers["Content-Type"] = "application/json"
        request_headers.update(headers or {})
        try:
            conn.request(method, path, body=body, headers=request_headers)
            response = conn.getresponse()
            payload = response.read()
            response_headers = dict(response.getheaders())
            parsed = json.loads(payload) if "application/json" in response_headers.get("Content-Type", "") else payload
            return response.status, parsed, response_headers
        finally:
            conn.close()

    def ok(self, method, path, data=None):
        status, payload, _ = self.request(method, path, data)
        assert status == 200, payload
        return payload

    def poll(self, job_id):
        deadline = time.monotonic() + 5
        events = []
        cursor = 0
        while time.monotonic() < deadline:
            result = self.ok("GET", f"/api/jobs/{job_id}?after={cursor}")
            assert result["cursor"] >= cursor
            cursor = result["cursor"]
            events.extend(result["events"])
            if result["status"] != "running":
                result["all_events"] = events
                return result
            time.sleep(0.01)
        pytest.fail("local job did not finish")


@contextmanager
def running_server(tmp_path, **defaults):
    settings = {"api_key": KEY, "model": "fake", "output_dir": tmp_path / "output", "lore_dir": tmp_path / "lore", **defaults}
    server = web.create_server(settings, port=0)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    try:
        yield Browser(server)
    finally:
        # Let deterministic cancellation finalizers finish even after a failed assertion.
        for client in ScriptedClient.instances:
            if not client.closed:
                client.loop.call_soon_threadsafe(client.release.set)
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        assert not thread.is_alive()
        assert all(client.closed for client in ScriptedClient.instances)


def extraction_request(**overrides):
    return {"novel_base64": base64.b64encode(NOVEL).decode("ascii"), "novel_name": "小说.txt", "encoding": "utf-8", **overrides}


def sample_lore(root: Path):
    root.mkdir()
    worldbook = [{"id": "world-1", "name": "雾港", "summary": "港口城。", "content": "秘密细节：钟楼在东边。", "tags": ["地点"], "metadata": {"source": "第一章"}}]
    characters = [{"id": "char-1", "name": "林默", "summary": "谨慎的旅人。", "content": "先观察再行动。", "isRoleplayable": True}, {"id": "char-2", "name": "路人", "content": "仅被提及。", "isRoleplayable": False}]
    for name, entries in (("worldbook", worldbook), ("characters", characters)):
        (root / f"{name}.json").write_text(json.dumps(entries, ensure_ascii=False), encoding="utf-8")
    return {path.name: path.read_bytes() for path in root.iterdir()}


def test_http_extraction_persists_cli_compatible_checkpoint_and_resumes(tmp_path):
    output = tmp_path / "output"
    novel = tmp_path / "novel.txt"
    novel.write_bytes(NOVEL)
    with running_server(tmp_path, novel=novel, novel_path=None, initial_view="extract", model="startup-model") as browser:
        config = browser.ok("GET", "/api/config")
        assert config["novel_path"] == str(novel)
        assert config["output_dir"] == str(output)
        assert config["has_api_key"] is True
        assert KEY not in json.dumps(config)
        preview = browser.ok("POST", "/api/chapters", extraction_request())
        assert preview["chapters"] == [{"index": 1, "title": "第一章 雾港", "characters": len("林默走进港口。")}]
        assert not output.exists()
        job = browser.ok("POST", "/api/extractions", extraction_request(model="fake"))
        done = browser.poll(job["job_id"])
        assert done["status"] == "completed", done
        assert ScriptedClient.instances[0].model == "fake"
        assert done["result"]["output_dir"] == str(output.resolve())
        events = done["all_events"]
        assert {"progress", "chapter_start", "input", "tool_call", "summary_start", "output_delta", "chapter_done"} <= {event["event"] for event in events}
        assert all("messages" not in event and "arguments" not in event for event in events)
        assert json.loads((output / "worldbook.json").read_text(encoding="utf-8"))[0]["name"] == "雾港"
        assert json.loads((output / "characters.json").read_text(encoding="utf-8")) == []
        checkpoint = json.loads((output / "progress.json").read_text(encoding="utf-8"))
        assert checkpoint["source_hash"] == hashlib.sha256(NOVEL).hexdigest()
        cli_config = {"model": "fake", "base_url": None, "instruction": config["instruction"], "max_tool_rounds": 8, "encoding": "utf-8"}
        assert checkpoint["config_hash"] == hashlib.sha256(json.dumps(cli_config, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        assert checkpoint["completed_chapters"] == [1]
        assert checkpoint["active_chapter"] is None
        call_count = sum(len(client.calls) for client in ScriptedClient.instances)
        resumed = browser.ok("POST", "/api/extractions", {"novel_path": str(novel), "model": "fake"})
        assert browser.poll(resumed["job_id"])["status"] == "completed"
        assert sum(len(client.calls) for client in ScriptedClient.instances) == call_count
        lore = browser.ok("GET", "/api/lore?" + urlencode({"lore_dir": output}))
        assert lore["worldbook"][0]["summary"] == "一座港口城。"
        status, downloaded, headers = browser.request("GET", "/api/download?" + urlencode({"lore_dir": output, "kind": "progress"}))
        assert status == 200 and downloaded == checkpoint
        assert headers["Content-Disposition"] == 'attachment; filename="progress.json"'
        assert "Access-Control-Allow-Origin" not in headers


def test_checkpoint_mismatch_does_not_create_or_overwrite_lore(tmp_path):
    output = tmp_path / "output"
    with running_server(tmp_path) as browser:
        completed = browser.ok("POST", "/api/extractions", extraction_request())
        assert browser.poll(completed["job_id"])["status"] == "completed"
        world = output / "worldbook.json"
        before = (output / "progress.json").read_bytes()
        world.unlink()
        status, error, _ = browser.request("POST", "/api/extractions", extraction_request(model="different"))
        assert status == 400 and "does not match" in error["error"]
        assert (output / "progress.json").read_bytes() == before
        assert not world.exists()
        changed = extraction_request(novel_base64=base64.b64encode(NOVEL + b"changed").decode())
        assert browser.request("POST", "/api/extractions", changed)[0] == 400
        assert not world.exists()


def test_cancel_holds_directory_guard_until_finalizer_and_resumes_tools(tmp_path):
    async def block_after_tool(client, messages, tools, on_text):
        if tools and messages[-1]["role"] == "tool":
            client.started.set()
            on_text("等待模型")
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                client.cancel_received.set()
                await client.release.wait()
                raise
        if tools:
            return ChatTurn("", [ToolCall("create", "create_lore_entry", json.dumps({"kind": "worldbook", "name": "雾港", "content": "有雾。", "summary": "港口。", "isRoleplayable": False}))])
        return ChatTurn("摘要", [])

    ScriptedClient.script = block_after_tool
    output = tmp_path / "output"
    with running_server(tmp_path) as browser:
        job_id = browser.ok("POST", "/api/extractions", extraction_request())["job_id"]
        client = ScriptedClient.instances[0]
        assert client.started.wait(3)
        assert browser.request("POST", "/api/extractions", extraction_request())[0] == 409
        checkpoint = json.loads((output / "progress.json").read_text(encoding="utf-8"))
        assert checkpoint["completed_requests"] == 1 and checkpoint["active_chapter"] == 1
        browser.ok("POST", f"/api/jobs/{job_id}/cancel")
        assert client.cancel_received.wait(3)
        assert browser.ok("GET", f"/api/jobs/{job_id}")["status"] == "running"
        assert browser.request("POST", "/api/extractions", extraction_request())[0] == 409
        browser.ok("POST", f"/api/jobs/{job_id}/cancel")
        client.loop.call_soon_threadsafe(client.release.set)
        assert browser.poll(job_id)["status"] == "cancelled"
        assert client.closed
        ScriptedClient.script = None
        resumed = browser.ok("POST", "/api/extractions", extraction_request())["job_id"]
        result = browser.poll(resumed)
        assert result["status"] == "completed", result
        assert any(event.get("resumed") for event in result["all_events"])
        assert len(json.loads((output / "worldbook.json").read_text(encoding="utf-8"))) == 1
        assert ScriptedClient.instances[-1].calls[0][-1]["role"] == "tool"


def test_lazy_chat_snapshot_readonly_tools_and_transactional_failure(tmp_path):
    lore = tmp_path / "lore"
    original = sample_lore(lore)

    async def chat_script(client, messages, tools, on_text):
        user_text = next(message["content"] for message in reversed(messages) if message["role"] == "user")
        if user_text == "失败的请求":
            raise RuntimeError(f'gateway rejected Bearer {KEY}; api_key={KEY}; "api_key": "secondary-secret"; https://user:secret-password@example.invalid')
        tool_messages = [message for message in messages if message["role"] == "tool"]
        current_tools = tool_messages[-2:]
        if not tool_messages:
            assert "秘密细节：钟楼在东边。" not in messages[0]["content"]
            return ChatTurn("让我查询。", [ToolCall("bad", "delete_lore_entry", '{"kind":"worldbook","entry_id":"world-1"}'), ToolCall("read", "read_lore", '{"kind":"worldbook","entry_id":"world-1"}')])
        assert "查询失败" in current_tools[0]["content"]
        assert "秘密细节：钟楼在东边。" in current_tools[1]["content"]
        on_text("钟楼")
        on_text("在东边。")
        return ChatTurn("钟楼在东边。", [])

    ScriptedClient.script = chat_script
    with running_server(tmp_path) as browser:
        loaded = browser.ok("POST", "/api/chats", {"lore_dir": str(lore)})
        assert loaded["worldbook_count"] == 1 and loaded["character_count"] == 2
        assert loaded["characters"][0]["isRoleplayable"] is True
        chat_id = loaded["chat_id"]
        for invalid in ({"mode": "cosplay"}, {"mode": "cosplay", "character_id": "char-2"}, {"load_mode": "bad"}, {"mode": "unknown"}):
            assert browser.request("POST", f"/api/chats/{chat_id}/messages", {"message": "继续", **invalid})[0] == 400
        assert ScriptedClient.instances[0].calls == []
        # A loaded chat uses a snapshot even if the source is subsequently edited.
        world_path = lore / "worldbook.json"
        world_path.write_text("[]", encoding="utf-8")
        before_turn = {name: (lore / name).read_bytes() for name in original}
        job = browser.ok("POST", f"/api/chats/{chat_id}/messages", {"message": "钟楼在哪里？", "load_mode": "lazy"})
        done = browser.poll(job["job_id"])
        assert done["result"]["response"] == "钟楼在东边。"
        assert done["result"]["summary_token_threshold"] == 32000
        assert done["result"]["summary_keep_turns"] == 8
        assert done["result"]["last_total_tokens"] is None
        assert sum(event["event"] == "round_start" for event in done["all_events"]) == 2
        assert any(event["event"] == "output_delta" for event in done["all_events"])
        failed = browser.ok("POST", f"/api/chats/{chat_id}/messages", {"message": "失败的请求", "load_mode": "lazy"})
        failure = browser.poll(failed["job_id"])
        assert failure["status"] == "failed"
        assert KEY not in json.dumps(failure) and "redacted" in failure["error"]
        assert "secondary-secret" not in failure["error"]
        assert "secret-password" not in failure["error"]
        subsequent = browser.ok("POST", f"/api/chats/{chat_id}/messages", {"message": "再问一次", "load_mode": "lazy"})
        assert browser.poll(subsequent["job_id"])["status"] == "completed"
        assert not any(message.get("content") == "失败的请求" for message in ScriptedClient.instances[0].calls[-1])
        assert {name: (lore / name).read_bytes() for name in original} == before_turn
        assert not (lore / "progress.json").exists()
        assert browser.ok("DELETE", f"/api/chats/{chat_id}") == {"ok": True}
        assert browser.request("POST", f"/api/chats/{chat_id}/messages", {"message": "继续"})[0] == 404

def test_chat_writing_task_sends_selected_prefix_and_brief(tmp_path):
    sample_lore(tmp_path / "lore")
    with running_server(tmp_path) as browser:
        loaded = browser.ok("POST", "/api/chats")
        route = f"/api/chats/{loaded['chat_id']}/messages"
        task = {
            "context": "林默推开门，屋内的灯忽然熄灭。",
            "scope": "sentence",
            "goal": "找出灯灭的原因。",
            "conflict": "门外传来第二个人的脚步声。",
            "target_words": 800,
        }
        job = browser.ok("POST", route, {"writing_task": task, "message": "保持克制。", "mode": "rewrite"})
        assert browser.poll(job["job_id"])["status"] == "completed"
        sent = next(message["content"] for message in ScriptedClient.instances[0].calls[0] if message["role"] == "user")
        assert "最近一句" in sent and task["context"] in sent
        assert task["goal"] in sent and task["conflict"] in sent
        assert "约 800 字" in sent and "保持克制。" in sent
        for invalid in (
            {"writing_task": {**task, "scope": "book"}},
            {"writing_task": task, "mode": "cosplay", "character_id": "char-1"},
        ):
            assert browser.request("POST", route, {"message": "", **invalid})[0] == 400
        assert len(ScriptedClient.instances[0].calls) == 1


@pytest.mark.parametrize("changes", [{"model": "next-model"}, {"base_url": "https://next.invalid/v1"}, {"api_key": "next-private-credential"}, {"model": "next-model", "base_url": "https://next.invalid/v1", "api_key": "next-private-credential"}])
def test_chat_connection_changes_preserve_context_and_history(tmp_path, changes):
    lore = tmp_path / "lore"
    sample_lore(lore)
    with running_server(tmp_path) as browser:
        loaded = browser.ok("POST", "/api/chats")
        route = f"/api/chats/{loaded['chat_id']}/messages"
        first = browser.ok("POST", route, {"message": "第一轮"})
        assert browser.poll(first["job_id"])["status"] == "completed"
        previous = ScriptedClient.instances[0]
        switched = browser.ok("POST", route, {"message": "更换连接后继续", **changes})
        assert browser.poll(switched["job_id"])["status"] == "completed"
        current = ScriptedClient.instances[-1]
        assert previous.closed and current is not previous
        assert current.model == changes.get("model", "fake")
        assert current.base_url == changes.get("base_url")
        assert current.api_key == changes.get("api_key", KEY)
        assert [message["content"] for message in current.calls[0] if message["role"] == "user"] == ["第一轮", "更换连接后继续"]
        assert any(message["role"] == "assistant" and message["content"] == "林默来到雾港。" for message in current.calls[0])
        invalid = browser.request("POST", route, {"message": "无效请求", "model": " "})
        assert invalid[0] == 400
        for message in ("沿用当前连接", "显式使用相同连接"):
            config = changes if message == "显式使用相同连接" else {}
            job = browser.ok("POST", route, {"message": message, **config})
            assert browser.poll(job["job_id"])["status"] == "completed"
        assert len(ScriptedClient.instances) == 2
        assert [message["content"] for message in current.calls[-1] if message["role"] == "user"] == ["第一轮", "更换连接后继续", "沿用当前连接", "显式使用相同连接"]
        history = browser.ok("GET", "/api/chat-history")["sessions"]
        assert [record["id"] for record in history] == [loaded["session_id"]]
        saved = (lore / "chat-history" / f"{loaded['session_id']}.json").read_text(encoding="utf-8")
        assert KEY not in saved and "next-private-credential" not in saved
        browser.ok("DELETE", f"/api/chats/{loaded['chat_id']}")
        assert current.closed


def test_chat_busy_cancel_and_server_close_close_clients_on_owner_loop(tmp_path):
    sample_lore(tmp_path / "lore")

    async def blocking_chat(client, messages, tools, on_text):
        client.started.set()
        on_text("尚未完成")
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            client.cancel_received.set()
            raise

    ScriptedClient.script = blocking_chat
    with running_server(tmp_path) as browser:
        chat_id = browser.ok("POST", "/api/chats")["chat_id"]
        job_id = browser.ok("POST", f"/api/chats/{chat_id}/messages", {"message": "不要保留"})["job_id"]
        client = ScriptedClient.instances[0]
        assert client.started.wait(3)
        assert browser.request("POST", f"/api/chats/{chat_id}/messages", {"message": "重叠"})[0] == 409
        assert browser.request("DELETE", f"/api/chats/{chat_id}")[0] == 409
        browser.ok("POST", f"/api/jobs/{job_id}/cancel")
        assert browser.poll(job_id)["status"] == "cancelled"
        assert client.cancel_received.wait(3)
        assert client.calls[0][-1]["content"] == "不要保留"
        # Leave a running turn for server_close to cancel and close on the same loop.
        next_job = browser.ok("POST", f"/api/chats/{chat_id}/messages", {"message": "最后一个"})["job_id"]
        deadline = time.monotonic() + 3
        while len(client.calls) < 2 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert len(client.calls) == 2
        assert not any(message.get("content") == "不要保留" for message in client.calls[-1])
        assert browser.ok("GET", f"/api/jobs/{next_job}")["status"] == "running"
    assert client.closed


def test_security_validation_and_readonly_missing_paths(tmp_path):
    missing = tmp_path / "missing"
    with running_server(tmp_path, api_key=None, novel_path=None) as browser:
        assert browser.ok("GET", "/api/config")["has_api_key"] is False
        assert browser.ok("POST", "/api/chapters", extraction_request())["total_characters"] > 0
        assert browser.request("POST", "/api/extractions", extraction_request())[0] == 400
        for path in ("/api/lore?" + urlencode({"lore_dir": missing}), "/api/download?" + urlencode({"lore_dir": missing, "kind": "worldbook"})):
            assert browser.request("GET", path)[0] in (400, 404)
        assert browser.request("POST", "/api/chats", {"lore_dir": str(missing)})[0] == 400
        assert not missing.exists()
        assert browser.request("GET", "/api/download?kind=../../secret")[0] == 400
        assert browser.request("GET", "/api/config", headers={"Host": "attacker.example"})[0] == 403
        assert browser.request("POST", "/api/chapters", extraction_request(), headers={"Origin": "https://attacker.example"})[0] == 403
        assert browser.request("POST", "/api/chapters", extraction_request(), headers={"Origin": "null"})[0] == 403
        assert browser.request("POST", "/api/chapters", extraction_request(), headers={"Content-Type": "text/plain"})[0] == 400
        assert browser.request("POST", "/api/chapters", raw=b"not-json")[0] == 400
        assert browser.request("POST", "/api/chapters", raw=b"[]")[0] == 400
        assert browser.request("POST", "/api/chapters", extraction_request(novel_base64="***"))[0] == 400
        assert browser.request("POST", "/api/chapters", extraction_request(encoding="not-an-encoding"))[0] == 400
        assert browser.request("GET", "/api/jobs/" + "0" * 32)[0] == 404
        assert browser.request("GET", "/../pyproject.toml")[0] == 404


def test_stream_retention_is_bounded_with_advancing_http_cursors(tmp_path):
    async def noisy(client, messages, tools, on_text):
        if tools:
            for index in range(4000):
                on_text(str(index) + ":" + "文" * 250)
            return ChatTurn("完成", [])
        return ChatTurn("摘要", [])

    ScriptedClient.script = noisy
    with running_server(tmp_path) as browser:
        job_id = browser.ok("POST", "/api/extractions", extraction_request())["job_id"]
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            status = browser.ok("GET", f"/api/jobs/{job_id}")
            if status["status"] != "running":
                break
            time.sleep(0.01)
        assert status["status"] == "completed"
        cursor = 0
        retained = []
        for _ in range(20):
            page = browser.ok("GET", f"/api/jobs/{job_id}?after={cursor}")
            assert page["cursor"] >= cursor
            assert len(page["events"]) <= 256
            retained.extend(page["events"])
            if page["cursor"] == cursor:
                break
            cursor = page["cursor"]
        else:
            pytest.fail("bounded event cursor did not catch up")
        assert len(retained) < 2048
        assert len(json.dumps(retained, ensure_ascii=False).encode()) < 550000
        assert any(event["event"] == "chapter_done" for event in retained)
        assert browser.request("GET", f"/api/jobs/{job_id}?after=-1")[0] == 400


@pytest.mark.parametrize("port", [-1, 65536, True, "8765"])
def test_invalid_server_ports_are_rejected(port):
    with pytest.raises(ValueError, match="port"):
        web.create_server({}, port=port)


def test_chat_history_survives_server_restart_and_restores_settings(tmp_path):
    lore = tmp_path / "lore"
    original = sample_lore(lore)

    async def final_answer(client, messages, tools, on_text):
        on_text("欢迎回来。")
        return ChatTurn("欢迎回来。", [])

    ScriptedClient.script = final_answer
    with running_server(tmp_path, resume="", summary_token_threshold=6000, summary_keep_turns=2) as browser:
        assert browser.ok("GET", "/api/config")["resume"] == ""
        assert browser.ok("GET", "/api/config")["summary_token_threshold"] == 6000
        assert browser.ok("GET", "/api/config")["summary_keep_turns"] == 2
        assert browser.ok("GET", "/api/chat-history")["sessions"] == []
        assert not (lore / "chat-history").exists()
        loaded = browser.ok("POST", "/api/chats")
        assert loaded["summary_token_threshold"] == 6000 and loaded["summary_keep_turns"] == 2
        session_id = loaded["session_id"]
        assert loaded["messages"] == []
        assert not (lore / "chat-history").exists()
        turn = browser.ok("POST", f"/api/chats/{loaded['chat_id']}/messages", {"message": "  回到雾港  ", "mode": "cosplay", "character_id": "char-1", "user_identity": "船客", "load_mode": "lazy"})
        assert browser.poll(turn["job_id"])["status"] == "completed"
        records = browser.ok("GET", "/api/chat-history")["sessions"]
        assert len(records) == 1
        assert records[0]["id"] == session_id and records[0]["title"] == "回到雾港"
        assert records[0]["nickname"] == "船客"
        assert KEY not in "".join(path.read_text(encoding="utf-8") for path in (lore / "chat-history").glob("*.json"))
        browser.ok("DELETE", f"/api/chats/{loaded['chat_id']}")
    with running_server(tmp_path) as browser:
        restored = browser.ok("POST", "/api/chats", {"session_id": ""})
        assert restored["session_id"] == session_id
        assert restored["summary_token_threshold"] == 6000 and restored["summary_keep_turns"] == 2
        assert restored["last_total_tokens"] is None
        assert restored["mode"] == "cosplay" and restored["load_mode"] == "lazy"
        assert restored["character_id"] == "char-1" and restored["user_identity"] == "船客"
        assert restored["messages"] == [{"role": "user", "content": "回到雾港"}, {"role": "assistant", "content": "欢迎回来。"}]
        next_turn = browser.ok("POST", f"/api/chats/{restored['chat_id']}/messages", {"message": "记得我吗？", "mode": "cosplay", "character_id": "char-1", "load_mode": "lazy", "user_identity": "船客"})
        assert browser.poll(next_turn["job_id"])["status"] == "completed"
        messages = ScriptedClient.instances[-1].calls[-1]
        assert any(message.get("content") == "回到雾港" for message in messages)
        assert browser.request("POST", "/api/chats", {"session_id": "../other"})[0] == 400
        assert {name: (lore / name).read_bytes() for name in original} == original
        assert not (lore / "progress.json").exists()


@pytest.mark.parametrize("save_error", [OSError, ValueError])
def test_history_save_failure_is_completed_turn_with_warning(tmp_path, monkeypatch, save_error):
    sample_lore(tmp_path / "lore")

    async def final_answer(client, messages, tools, on_text):
        on_text("已完成的回复")
        return ChatTurn("已完成的回复", [])

    def cannot_save(self, record):
        raise save_error(f"disk full api_key={KEY}")

    ScriptedClient.script = final_answer
    with running_server(tmp_path) as browser:
        chat_id = browser.ok("POST", "/api/chats")["chat_id"]
        with monkeypatch.context() as patch:
            patch.setattr(web.ChatHistoryStore, "save", cannot_save)
            first = browser.ok("POST", f"/api/chats/{chat_id}/messages", {"message": "第一次请求"})
            done = browser.poll(first["job_id"])
            assert done["status"] == "completed"
            assert done["result"]["response"] == "已完成的回复"
            assert "could not be saved" in done["result"]["warning"]
            assert KEY not in done["result"]["warning"]
            assert len(ScriptedClient.instances[0].calls) == 1
        second = browser.ok("POST", f"/api/chats/{chat_id}/messages", {"message": "第二次请求"})
        assert browser.poll(second["job_id"])["status"] == "completed"
        assert any(message.get("content") == "第一次请求" for message in ScriptedClient.instances[0].calls[-1])
        assert len(browser.ok("GET", "/api/chat-history")["sessions"]) == 1


@pytest.mark.parametrize("mode,extra", [("rewrite", {"rewrite": True}), ("roleplay", {"roleplay": "林默"})])
def test_extraction_modes_match_cli_checkpoint_identity(tmp_path, mode, extra):
    with running_server(tmp_path, base_url="") as browser:
        request = extraction_request(mode=mode, roleplay_character="林默")
        job_id = browser.ok("POST", "/api/extractions", request)["job_id"]
        assert browser.poll(job_id)["status"] == "completed"
        progress = json.loads((tmp_path / "output" / "progress.json").read_text(encoding="utf-8"))
        config = browser.ok("GET", "/api/config")
        run_config = {"model": "fake", "base_url": "", "instruction": config["instruction"], "max_tool_rounds": 8, "encoding": "utf-8", **extra}
        assert progress["config_hash"] == hashlib.sha256(json.dumps(run_config, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()


def test_static_assets_are_served_locally_with_security_headers(tmp_path):
    with running_server(tmp_path) as browser:
        for route, content_type in (("/", "text/html"), ("/extract", "text/html"), ("/library", "text/html"), ("/chat", "text/html"), ("/app.js", "text/javascript"), ("/style.css", "text/css")):
            status, content, headers = browser.request("GET", route)
            assert status == 200
            assert isinstance(content, bytes) and len(content) > 0
            assert headers["Content-Type"].startswith(content_type)
            assert headers["X-Content-Type-Options"] == "nosniff"
            assert "frame-ancestors 'none'" in headers["Content-Security-Policy"]
            assert "Access-Control-Allow-Origin" not in headers
        for route in ("/", "/extract", "/library", "/chat"):
            status, content, _ = browser.request("HEAD", route)
            assert status == 200 and content == b""


def test_environment_defaults_and_blank_request_key_are_inherited(tmp_path, monkeypatch):
    sample_lore(tmp_path / "lore")
    monkeypatch.setenv("OPENAI_API_KEY", KEY)
    monkeypatch.setenv("OPENAI_BASE_URL", "https://example.invalid/v1")
    monkeypatch.setenv("LOREWRITER_MODEL", "environment-model")
    with running_server(tmp_path, api_key=None, model=None, base_url=None) as browser:
        config = browser.ok("GET", "/api/config")
        assert config["model"] == "environment-model"
        assert config["base_url"] == "https://example.invalid/v1"
        assert config["has_api_key"] is True
        browser.ok("POST", "/api/chats", {"api_key": ""})
        client = ScriptedClient.instances[0]
        assert client.api_key == KEY and client.model == "environment-model"
        assert client.base_url == "https://example.invalid/v1"


def test_chat_summary_settings_validate_and_long_history_is_accepted(tmp_path):
    lore = tmp_path / "lore"
    sample_lore(lore)
    history = ChatHistoryStore(lore / "chat-history")
    messages = []
    for index in range(101):
        messages.extend([
            {"role": "user", "content": f"问题 {index}"},
            {"role": "assistant", "content": f"回答 {index}"},
        ])
    record = ChatRecord(messages=messages, summary_token_threshold=30000, summary_keep_turns=6)
    history.save(record)

    with running_server(tmp_path, summary_token_threshold=5000, summary_keep_turns=4) as browser:
        config = browser.ok("GET", "/api/config")
        assert config["summary_token_threshold"] == 5000
        assert config["summary_keep_turns"] == 4
        loaded = browser.ok("POST", "/api/chats", {"session_id": record.id})
        assert loaded["summary_token_threshold"] == 30000
        assert loaded["summary_keep_turns"] == 6
        route = f"/api/chats/{loaded['chat_id']}/messages"
        invalid_settings = (
            {"summary_token_threshold": True},
            {"summary_token_threshold": -1},
            {"summary_token_threshold": 10_000_001},
            {"summary_token_threshold": 1.5},
            {"summary_keep_turns": False},
            {"summary_keep_turns": -1},
            {"summary_keep_turns": 1001},
            {"summary_keep_turns": 2.5},
        )
        for invalid in invalid_settings:
            assert browser.request("POST", route, {"message": "无效配置", **invalid})[0] == 400
        client = ScriptedClient.instances[-1]
        assert client.calls == []

        job = browser.ok("POST", route, {"message": "继续长对话"})
        done = browser.poll(job["job_id"])
        assert done["status"] == "completed", done
        assert sum(message["role"] == "user" for message in client.calls[0]) == 102
        assert done["result"]["summary_token_threshold"] == 30000
        assert done["result"]["summary_keep_turns"] == 6
