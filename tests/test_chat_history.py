from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

import lorewriter.chat_history as history
from lorewriter.chat_history import ChatHistoryStore, ChatRecord


SESSION_ID = "a" * 32
CREATED_AT = "2026-01-01T00:00:00+00:00"
UPDATED_AT = "2026-01-02T03:04:05+00:00"


def make_record(**overrides: Any) -> ChatRecord:
    values: dict[str, Any] = {
        "id": SESSION_ID,
        "created_at": CREATED_AT,
        "updated_at": CREATED_AT,
        "messages": [
            {"role": "user", "content": "  请继续\n 港口的故事。  "},
            {"role": "assistant", "content": "林默走向港口。"},
        ],
    }
    values.update(overrides)
    return ChatRecord(**values)


def make_payload(**overrides: Any) -> dict[str, Any]:
    values: dict[str, Any] = {
        "version": 1,
        "id": SESSION_ID,
        "created_at": CREATED_AT,
        "updated_at": UPDATED_AT,
        "mode": "continuation",
        "load_mode": "full",
        "character_id": None,
        "nickname": "读者",
        "messages": [
            {"role": "user", "content": "继续"},
            {"role": "assistant", "content": "故事继续。"},
        ],
    }
    values.update(overrides)
    return values


def make_v2_payload(**overrides: Any) -> dict[str, Any]:
    values = make_payload(
        version=2,
        summary="",
        summarized_messages=0,
        last_total_tokens=None,
        summary_token_threshold=history.DEFAULT_SUMMARY_TOKEN_THRESHOLD,
        summary_keep_turns=history.DEFAULT_SUMMARY_KEEP_TURNS,
    )
    values.update(overrides)
    return values


def write_payload(root: Path, payload: Any, session_id: str = SESSION_ID) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    path = root / f"{session_id}.json"
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


def tool_call(call_id: str = "call-1", **overrides: Any) -> dict[str, Any]:
    value: dict[str, Any] = {
        "id": call_id,
        "type": "function",
        "function": {
            "name": "read_lore",
            "arguments": ' {"kind": "worldbook", "entry_id": "港口"} ',
        },
    }
    value.update(overrides)
    return value


def lazy_messages() -> list[dict[str, Any]]:
    return [
        {"role": "user", "content": "先查资料再续写。"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [tool_call(), tool_call("call-2")],
        },
        {"role": "tool", "tool_call_id": "call-2", "content": "角色：林默\n在港口。"},
        {"role": "tool", "tool_call_id": "call-1", "content": "港口：大雾弥漫。"},
        {
            "role": "assistant",
            "content": "再查一项。",
            "tool_calls": [tool_call("call-3")],
        },
        {"role": "tool", "tool_call_id": "call-3", "content": "查询失败：条目不存在"},
        {"role": "assistant", "content": "林默走入大雾。"},
        {"role": "user", "content": "然后呢？"},
        {"role": "assistant", "content": "他听到了钟声。"},
    ]




@pytest.mark.parametrize(
    ("messages", "title"),
    [
        ([], "新对话"),
        ([{"role": "assistant", "content": "开场"}], "新对话"),
        ([{"role": "user", "content": "  第一行\n\t 第二行  "}], "第一行 第二行"),
        ([{"role": "user", "content": "故" * 81}], "故" * 80),
        ([{"role": "user", "content": "第一条"}, {"role": "user", "content": "第二条"}], "第一条"),
    ],
)
def test_title_uses_first_user_message(messages, title) -> None:
    assert ChatRecord(messages=messages).title == title


@pytest.mark.parametrize("messages", [None, lazy_messages()])
@pytest.mark.parametrize("mode", ["continuation", "rewrite", "cosplay"])
def test_all_settings_and_complete_context_round_trip(tmp_path, monkeypatch, messages, mode) -> None:
    root = tmp_path / "nested" / "history"
    store = ChatHistoryStore(root)
    assert not root.exists()
    monkeypatch.setattr(history, "utc_now", lambda: UPDATED_AT)
    record = make_record(
        mode=mode,
        load_mode="lazy" if messages is not None else "full",
        character_id="character-林默" if mode == "cosplay" else None,
        nickname="访客·苏晴",
        **({"messages": messages} if messages is not None else {}),
    )
    original_messages = copy.deepcopy(record.messages)
    assert store.save(record) is None
    assert record.updated_at == UPDATED_AT
    assert record.created_at == CREATED_AT
    loaded = store.load(record.id)
    assert loaded == record
    assert loaded.messages == original_messages
    assert loaded.messages is not record.messages
    assert loaded.title == record.title
    assert store.load() == record
    assert store.list_sessions() == [record]
    path = root / f"{record.id}.json"
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload == {
        "version": 2,
        "id": record.id,
        "created_at": CREATED_AT,
        "updated_at": UPDATED_AT,
        "mode": mode,
        "load_mode": record.load_mode,
        "character_id": record.character_id,
        "nickname": "访客·苏晴",
        "messages": original_messages,
        "summary": "",
        "summarized_messages": 0,
        "last_total_tokens": None,
        "summary_token_threshold": history.DEFAULT_SUMMARY_TOKEN_THRESHOLD,
        "summary_keep_turns": history.DEFAULT_SUMMARY_KEEP_TURNS,
    }
    assert "api_key" not in payload
    assert list(root.iterdir()) == [path]
    original_bytes = path.read_bytes()
    loaded.nickname = "仅修改内存"
    loaded.messages[0]["content"] = "另一个问题"
    assert path.read_bytes() == original_bytes
    assert store.load(record.id) == record


def test_legacy_v1_history_loads_defaults_without_rewriting(tmp_path) -> None:
    path = write_payload(tmp_path, make_payload())
    original_bytes = path.read_bytes()

    record = ChatHistoryStore(tmp_path).load(SESSION_ID)

    assert record.summary == ""
    assert record.summarized_messages == 0
    assert record.last_total_tokens is None
    assert record.summary_token_threshold == history.DEFAULT_SUMMARY_TOKEN_THRESHOLD
    assert record.summary_keep_turns == history.DEFAULT_SUMMARY_KEEP_TURNS
    assert path.read_bytes() == original_bytes


def test_v2_summary_and_usage_round_trip_with_complete_tool_history(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(history, "utc_now", lambda: UPDATED_AT)
    messages = lazy_messages()
    record = make_record(
        load_mode="lazy",
        messages=messages,
        summary="林默已进入港口并听见钟声。",
        summarized_messages=7,
        last_total_tokens=45123,
        summary_token_threshold=30000,
        summary_keep_turns=5,
    )
    store = ChatHistoryStore(tmp_path / "history")

    store.save(record)
    loaded = store.load(record.id)

    assert loaded == record
    assert loaded.messages == messages
    payload = json.loads((store.root / f"{record.id}.json").read_text(encoding="utf-8"))
    assert payload["version"] == 2
    assert payload["summary"] == record.summary
    assert payload["summarized_messages"] == 7
    assert payload["last_total_tokens"] == 45123
    assert payload["messages"] == messages


@pytest.mark.parametrize(
    "messages",
    [
        [],
        [{"role": "user", "content": "模型回复为空"}],
        [
            {"role": "user", "content": "模型回复为空"},
            {"role": "user", "content": "下一次提问"},
        ],
        lazy_messages()[:6],
        lazy_messages()[:6] + [{"role": "user", "content": "工具后最终回复为空，继续。"}],
    ],
)
def test_empty_final_replies_allow_user_or_paired_tool_tail(tmp_path, monkeypatch, messages) -> None:
    monkeypatch.setattr(history, "utc_now", lambda: UPDATED_AT)
    store = ChatHistoryStore(tmp_path / "history")
    record = make_record(load_mode="lazy", messages=messages)
    store.save(record)
    assert store.load(record.id).messages == messages


def test_missing_history_never_creates_directory(tmp_path) -> None:
    root = tmp_path / "history"
    store = ChatHistoryStore(root)
    assert store.list_sessions() == []
    for session_id in (None, SESSION_ID):
        with pytest.raises(ValueError) as error:
            store.load(session_id)
        assert str(root) in str(error.value)
    assert not root.exists()


def test_latest_sorting_uses_timestamp_then_id_and_sessions_remain_independent(tmp_path, monkeypatch) -> None:
    store = ChatHistoryStore(tmp_path / "history")
    # Lexical ordering would put this +08:00 timestamp ahead of the later UTC instant.
    dates = iter([
        "2026-01-03T01:00:00+08:00",
        "2026-01-03T00:00:00+00:00",
        "2026-01-03T00:00:00+00:00",
        "2026-01-04T00:00:00+00:00",
    ])
    monkeypatch.setattr(history, "utc_now", lambda: next(dates))
    oldest = make_record(id="1" * 32)
    later_b = make_record(id="b" * 32, messages=[{"role": "user", "content": "乙"}])
    later_a = make_record(id="a" * 32, messages=[{"role": "user", "content": "甲"}])
    for record in (oldest, later_b, later_a):
        store.save(record)
    assert [item.id for item in store.list_sessions()] == [later_a.id, later_b.id, oldest.id]
    assert store.load().id == later_a.id
    later_b.messages.append({"role": "assistant", "content": "只更新乙会话"})
    store.save(later_b)
    assert [item.id for item in store.list_sessions()] == [later_b.id, later_a.id, oldest.id]
    assert store.load() == later_b
    assert store.load(later_a.id) == later_a
    assert store.load(oldest.id) == oldest
    assert store.load(later_b.id).created_at == CREATED_AT


@pytest.mark.parametrize("session_id", ["", "../outside", "..\\outside", "/tmp/history", "a" * 31, "a" * 33, "A" * 32, "g" * 32, "a" * 32 + "\n", 123, True])
def test_invalid_ids_cannot_load_or_save(tmp_path, session_id) -> None:
    root = tmp_path / "history"
    store = ChatHistoryStore(root)
    for operation in (lambda: store.load(session_id), lambda: store.save(make_record(id=session_id))):
        with pytest.raises(ValueError, match="invalid session id") as error:
            operation()
        assert str(root) in str(error.value)
    assert not root.exists()


@pytest.mark.parametrize("raw", ["{", "[]", "null", "\ufffd", '{"version":1}', '{"version":2}'])
def test_corrupt_history_reports_path_without_modifying_file(tmp_path, raw) -> None:
    root = tmp_path / "history"
    root.mkdir()
    path = root / f"{SESSION_ID}.json"
    path.write_text(raw, encoding="utf-8")
    original_bytes = path.read_bytes()
    store = ChatHistoryStore(root)
    for operation in (lambda: store.load(SESSION_ID), store.list_sessions, store.load):
        with pytest.raises(ValueError) as error:
            operation()
        assert str(path) in str(error.value)
        assert path.read_bytes() == original_bytes


def test_invalid_utf8_is_a_value_error_with_path(tmp_path) -> None:
    path = tmp_path / f"{SESSION_ID}.json"
    path.write_bytes(b"\xff\xfe")
    with pytest.raises(ValueError) as error:
        ChatHistoryStore(tmp_path).load(SESSION_ID)
    assert str(path) in str(error.value)
    assert path.read_bytes() == b"\xff\xfe"


@pytest.mark.parametrize(
    ("field", "invalid"),
    [
        ("version", 3), ("version", True), ("version", "1"),
        ("id", "b" * 32), ("id", 123),
        ("created_at", "yesterday"), ("created_at", None),
        ("updated_at", "2026-99-99"), ("updated_at", 123),
        ("mode", "roleplay"), ("mode", []),
        ("load_mode", "other"), ("load_mode", False),
        ("character_id", {}), ("nickname", 4), ("messages", {}),
    ],
)
def test_invalid_record_fields_are_rejected_with_path_and_reason(tmp_path, field, invalid) -> None:
    path = write_payload(tmp_path, make_payload(**{field: invalid}))
    with pytest.raises(ValueError) as error:
        ChatHistoryStore(tmp_path).load(SESSION_ID)
    assert str(path) in str(error.value)
    assert field in str(error.value)


@pytest.mark.parametrize("missing", ["version", "id", "created_at", "updated_at", "mode", "load_mode", "character_id", "nickname", "messages"])
def test_missing_schema_fields_are_rejected(tmp_path, missing) -> None:
    payload = make_payload()
    del payload[missing]
    path = write_payload(tmp_path, payload)
    with pytest.raises(ValueError) as error:
        ChatHistoryStore(tmp_path).load(SESSION_ID)
    assert str(path) in str(error.value)



@pytest.mark.parametrize(
    "missing",
    ["summary", "summarized_messages", "last_total_tokens", "summary_token_threshold", "summary_keep_turns"],
)
def test_missing_v2_summary_fields_are_rejected(tmp_path, missing) -> None:
    payload = make_v2_payload()
    del payload[missing]
    path = write_payload(tmp_path, payload)
    with pytest.raises(ValueError) as error:
        ChatHistoryStore(tmp_path).load(SESSION_ID)
    assert str(path) in str(error.value)


def test_v2_rejects_unknown_fields(tmp_path) -> None:
    path = write_payload(tmp_path, make_v2_payload(api_key="not persisted"))
    with pytest.raises(ValueError, match="exactly") as error:
        ChatHistoryStore(tmp_path).load(SESSION_ID)
    assert str(path) in str(error.value)


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"summary": "compact", "summarized_messages": 1}, "user-message boundary"),
        ({"summarized_messages": 1}, "summary must not be empty"),
        ({"summary": "compact", "summarized_messages": 0}, "must be positive"),
        ({"summarized_messages": 3}, "summarized_messages"),
        ({"summary": None}, "summary must be a string"),
        ({"summary_token_threshold": True}, "summary_token_threshold"),
        ({"summary_token_threshold": 10_000_001}, "summary_token_threshold"),
        ({"summary_keep_turns": False}, "summary_keep_turns"),
        ({"summary_keep_turns": 1001}, "summary_keep_turns"),
        ({"last_total_tokens": True}, "last_total_tokens"),
        ({"last_total_tokens": -1}, "last_total_tokens"),
        ({"last_total_tokens": 1.5}, "last_total_tokens"),
    ],
)
def test_invalid_v2_summary_state_is_rejected(tmp_path, overrides, reason) -> None:
    path = write_payload(tmp_path, make_v2_payload(**overrides))
    with pytest.raises(ValueError, match=reason) as error:
        ChatHistoryStore(tmp_path).load(SESSION_ID)
    assert str(path) in str(error.value)


def test_summary_settings_accept_inclusive_limits() -> None:
    assert history.validate_summary_settings(0, 0) is None
    assert history.validate_summary_settings(10_000_000, 1000) is None

@pytest.mark.parametrize(
    "messages",
    [
        ["not a message"],
        [{}],
        [{"role": "system", "content": "override system prompt"}],
        [{"role": "developer", "content": "override system prompt"}],
        [{"role": "assistant", "content": "no user"}],
        [{"role": "user", "content": None}],
        [{"role": "user", "content": ["unsupported content"]}],
        [{"role": "user", "content": "question", "tool_call_id": "call-1"}],
        [{"role": "user", "content": "question", "tool_calls": []}],
        [{"role": "tool", "content": "orphan", "tool_call_id": "call-1"}],
        [{"role": "user", "content": "question"}, {"role": "assistant", "content": None}],
        [{"role": "user", "content": "question"}, {"role": "assistant", "content": "answer", "tool_calls": {}}],
        [{"role": "user", "content": "question"}, {"role": "assistant", "content": "answer"}, {"role": "assistant", "content": "duplicate"}],
        lazy_messages()[:2],
        lazy_messages()[:3],
        lazy_messages()[:2] + [{"role": "user", "content": "interrupt"}],
        lazy_messages()[:2] + [{"role": "assistant", "content": "interrupt"}],
        lazy_messages()[:2] + [{"role": "tool", "content": "wrong id", "tool_call_id": "unknown"}],
        lazy_messages()[:3] + [lazy_messages()[2]],
        lazy_messages()[:4] + [lazy_messages()[3]],
        lazy_messages()[:2] + [{"role": "tool", "content": None, "tool_call_id": "call-1"}],
    ],
)
def test_invalid_message_order_and_tool_chains_are_rejected(tmp_path, messages) -> None:
    path = write_payload(tmp_path, make_payload(messages=messages))
    with pytest.raises(ValueError, match="messages") as error:
        ChatHistoryStore(tmp_path).load(SESSION_ID)
    assert str(path) in str(error.value)


@pytest.mark.parametrize(
    "calls",
    [
        [None],
        [tool_call(call_id="")],
        [tool_call(call_id=12)],
        [tool_call(type="other")],
        [tool_call(function={})],
        [tool_call(function={"name": "", "arguments": "{}"})],
        [tool_call(function={"name": "read_lore", "arguments": {}})],
        [tool_call(), tool_call()],
    ],
)
def test_malformed_tool_calls_are_rejected(tmp_path, calls) -> None:
    messages = [
        {"role": "user", "content": "question"},
        {"role": "assistant", "content": None, "tool_calls": calls},
    ]
    write_payload(tmp_path, make_payload(messages=messages))
    with pytest.raises(ValueError, match="tool call"):
        ChatHistoryStore(tmp_path).load(SESSION_ID)


def test_invalid_tool_arguments_are_preserved_for_failed_tool_results(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(history, "utc_now", lambda: UPDATED_AT)
    messages = [
        {"role": "user", "content": "question"},
        {"role": "assistant", "content": None, "tool_calls": [tool_call(function={"name": "read_lore", "arguments": "not json"})]},
        {"role": "tool", "tool_call_id": "call-1", "content": "查询失败：参数不是 JSON"},
    ]
    record = make_record(messages=messages, load_mode="lazy")
    store = ChatHistoryStore(tmp_path)
    store.save(record)
    assert store.load(SESSION_ID).messages == messages


def test_tool_ids_may_repeat_between_completed_turns(tmp_path) -> None:
    messages = lazy_messages() + lazy_messages()
    store = ChatHistoryStore(tmp_path / "history")
    record = make_record(messages=messages)
    store.save(record)
    assert store.load(record.id).messages == messages


def test_listing_does_not_silently_skip_corruption_or_invalid_filenames(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(history, "utc_now", lambda: UPDATED_AT)
    store = ChatHistoryStore(tmp_path)
    store.save(make_record())
    path = tmp_path / f"{'b' * 32}.json"
    path.write_text("not json", encoding="utf-8")
    with pytest.raises(ValueError) as error:
        store.list_sessions()
    assert str(path) in str(error.value)
    path.unlink()
    invalid = write_payload(tmp_path, make_payload(), "invalid")
    with pytest.raises(ValueError, match="invalid session id") as error:
        store.list_sessions()
    assert str(invalid.parent) in str(error.value)


def test_replacement_failure_keeps_old_snapshot_timestamp_and_cleans_temp(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(history, "utc_now", lambda: UPDATED_AT)
    store = ChatHistoryStore(tmp_path / "history")
    record = make_record()
    store.save(record)
    path = store.root / f"{record.id}.json"
    old_bytes = path.read_bytes()
    old_record = store.load(record.id)
    next_update = "2026-01-03T00:00:00+00:00"
    monkeypatch.setattr(history, "utc_now", lambda: next_update)
    record.nickname = "新称呼"
    record.messages.append({"role": "user", "content": "新的完整回合，模型回复为空。"})
    replace_calls = []

    def fail_replace(source, destination):
        source = Path(source)
        destination = Path(destination)
        replace_calls.append((source, destination))
        assert source.parent == store.root
        assert destination == path
        assert source.name.startswith(f".{path.name}.")
        assert source.suffix == ".tmp"
        assert json.loads(source.read_text(encoding="utf-8"))["updated_at"] == next_update
        raise OSError("simulated replacement failure")

    monkeypatch.setattr(history.os, "replace", fail_replace)
    with pytest.raises(OSError, match="simulated replacement failure"):
        store.save(record)
    assert len(replace_calls) == 1
    assert record.updated_at == UPDATED_AT
    assert path.read_bytes() == old_bytes
    assert store.load(record.id) == old_record
    assert list(store.root.iterdir()) == [path]


def test_failed_first_save_leaves_no_history_or_temp_file(tmp_path, monkeypatch) -> None:
    store = ChatHistoryStore(tmp_path / "history")
    record = make_record()
    monkeypatch.setattr(history, "utc_now", lambda: UPDATED_AT)

    def fail_replace(source, destination):
        raise OSError("simulated replacement failure")

    monkeypatch.setattr(history.os, "replace", fail_replace)
    with pytest.raises(OSError, match="simulated replacement failure"):
        store.save(record)
    assert record.updated_at == CREATED_AT
    assert list(store.root.iterdir()) == []
    assert store.list_sessions() == []


def test_invalid_snapshot_is_not_saved_and_does_not_create_directory(tmp_path) -> None:
    root = tmp_path / "history"
    store = ChatHistoryStore(root)
    record = make_record(messages=[{"role": "system", "content": "not history"}])
    with pytest.raises(ValueError, match="invalid role") as error:
        store.save(record)
    assert str(root / f"{record.id}.json") in str(error.value)
    assert record.updated_at == CREATED_AT
    assert not root.exists()
