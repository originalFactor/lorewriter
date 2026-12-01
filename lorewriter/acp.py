"""Newline-delimited ACP v1 bridge to the LoreWriter SDK (no model fallback)."""
from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
import os
import re
import stat
import sys
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO, Callable
from uuid import uuid4

from .chat_history import ChatHistoryStore
from .models import LoreEntry
from .monitor import NullMonitor
from .sdk import LoreWriter

REQUEST_PREFIX = "LOREWRITER_REQUEST_V1\n"
UPLOAD_PREFIX = "LOREWRITER_UPLOAD_V1\n"
COMMIT = "LOREWRITER_COMMIT_V1"
MAX_LINE = 192_000
MAX_REQUEST = 64 * 1024 * 1024
MAX_FILE = 128 * 1024 * 1024
MAX_WORKSPACE = 256 * 1024 * 1024
MAX_PROJECT = 1024 * 1024 * 1024
MAX_OUTPUT = 1024 * 1024
MAX_SESSIONS = 64
ID_PATTERN = re.compile(r"[0-9a-f]{32}\Z")
RECOVERY = (
    "This session has an interrupted or failed operation with an uncertain outcome. "
    "No paid call was replayed. Create a new ACP session to continue; inspect the old "
    "private workspace before explicitly starting a new operation."
)


class RpcError(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _invalid(message: str) -> RpcError:
    return RpcError(-32602, message)


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _loads(text: str) -> Any:
    def reject_constant(value: str) -> None:
        raise ValueError("Non-finite JSON number")

    return json.loads(text, parse_constant=reject_constant)


def _failure_detail(exc: Exception) -> str:
    detail = str(exc)[:4096]
    for key, value in os.environ.items():
        if value and any(part in key.upper() for part in ("KEY", "TOKEN", "SECRET", "PASSWORD", "AUTH")):
            detail = detail.replace(value, "[redacted]")
    detail = re.sub(r"(?i)(bearer\s+|api[_-]?key[=:]\s*)[^\s,\"']+", r"\1[redacted]", detail)
    return f"{type(exc).__name__}: {detail}"


def _id(value: Any) -> str:
    if not isinstance(value, str) or ID_PATTERN.fullmatch(value) is None:
        raise _invalid("Session and history IDs must be 32 lowercase hexadecimal characters.")
    return value


def _safe_node(path: Path) -> os.stat_result:
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
        raise _invalid("Links and reparse points are not allowed in the private workspace.")
    if stat.S_ISREG(info.st_mode) and info.st_nlink != 1:
        raise _invalid("Hard-linked workspace files are not allowed.")
    if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
        raise _invalid("Only regular files and directories are allowed in the workspace.")
    return info


def _tree_size(root: Path, limit: int) -> int:
    _safe_node(root)
    size = count = 0
    pending = [root]
    while pending:
        for path in pending.pop().iterdir():
            info = _safe_node(path)
            count += 1
            if count > 4096:
                raise _invalid("Private workspace file count quota exceeded.")
            if stat.S_ISDIR(info.st_mode):
                pending.append(path)
            else:
                if info.st_size > MAX_FILE:
                    raise _invalid("Private workspace file size quota exceeded.")
                size += info.st_size
                if size > limit:
                    raise _invalid("Private workspace storage quota exceeded.")
    return size


def _write_text(path: Path, text: str) -> None:
    data = text.encode("utf-8")
    if len(data) > MAX_FILE:
        raise _invalid("Private state file size quota exceeded.")
    if path.exists() or path.is_symlink():
        _safe_node(path)
    fd, temporary = tempfile.mkstemp(prefix=".acp-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _read_json(path: Path) -> Any:
    if _safe_node(path).st_size > MAX_FILE:
        raise _invalid("Private state file size quota exceeded.")
    return _loads(path.read_text(encoding="utf-8"))


def _lease(path: Path) -> BinaryIO:
    if path.exists() or path.is_symlink():
        _safe_node(path)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    handle = os.fdopen(fd, "r+b")
    try:
        if os.fstat(fd).st_size == 0:
            handle.write(b"\0")
            handle.flush()
        handle.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        raise RpcError(-32001, "Session is already open in another worker.") from None
    return handle


def _envelope(text: str) -> dict[str, Any]:
    if not text.startswith(REQUEST_PREFIX):
        raise _invalid("The first prompt must start with LOREWRITER_REQUEST_V1 followed by a newline.")
    try:
        value = _loads(text[len(REQUEST_PREFIX):])
    except (ValueError, RecursionError):
        raise _invalid("Invalid LoreWriter request JSON.") from None
    if not isinstance(value, dict) or type(value.get("version")) is not int or value["version"] != 1:
        raise _invalid("Expected LoreWriter request version 1.")
    if value.get("action") not in ("extract", "chat"):
        raise _invalid("Action must be extract or chat.")
    for key in ("novelId", "title", "nickname", "instruction", "message"):
        if not isinstance(value.get(key), str):
            raise _invalid("novelId, title, nickname, instruction and message must be strings.")
    if not value["novelId"].strip():
        raise _invalid("novelId must not be empty.")
    if value.get("mode") not in ("continuation", "fanfic", "cosplay"):
        raise _invalid("Mode must be continuation, fanfic or cosplay.")
    if value.get("loadMode") not in ("full", "lazy"):
        raise _invalid("loadMode must be full or lazy.")
    if value.get("sourceText") is not None and not isinstance(value["sourceText"], str):
        raise _invalid("sourceText must be a string or null.")
    if value["action"] == "extract" and not (value.get("sourceText") or "").strip():
        raise _invalid("Extraction requires nonempty sourceText.")
    if value["action"] == "chat" and not value["message"].strip():
        raise _invalid("Initial chat message must not be empty.")
    if value.get("progress") is not None and not isinstance(value["progress"], dict):
        raise _invalid("progress must be an object or null.")
    for key in ("worldbook", "characters"):
        if not isinstance(value.get(key), list):
            raise _invalid("worldbook and characters must be arrays.")
        try:
            for entry in value[key]:
                LoreEntry.from_dict(entry)
        except (ValueError, TypeError):
            raise _invalid("Invalid imported lore entry.") from None
    histories = value.get("chatHistory")
    if not isinstance(histories, dict) or len(histories) > 128:
        raise _invalid("chatHistory must be a mapping of at most 128 saved histories.")
    for history_id, saved in histories.items():
        _id(history_id)
        if not isinstance(saved, (dict, str)):
            raise _invalid("Saved histories must be JSON objects or JSON strings.")
    if value.get("historyId") is not None:
        _id(value["historyId"])
        if value["historyId"] not in histories:
            raise _invalid("historyId must select an imported chat history.")
    character_id = value.get("characterId")
    if character_id is not None and not isinstance(character_id, str):
        raise _invalid("characterId must be a string or null.")
    if value["mode"] == "cosplay" and not any(
        entry.get("id") == character_id and entry.get("isRoleplayable") is True
        for entry in value["characters"]
    ):
        raise _invalid("Cosplay requires a selected isRoleplayable=true character card.")
    return value


@dataclass
class Session:
    id: str
    cwd: Path
    path: Path
    state: dict[str, Any]
    lease: BinaryIO

    @property
    def sdk_path(self) -> Path:
        return self.path / "sdk"

    def check_quota(self) -> None:
        _tree_size(self.path, MAX_WORKSPACE)
        _tree_size(self.path.parent, MAX_PROJECT)

    def save(self) -> None:
        self.check_quota()
        text = _json(self.state)
        existing = self.path / "state.json"
        old_size = existing.stat().st_size if existing.exists() else 0
        growth = len(text.encode("utf-8")) - old_size
        if _tree_size(self.path, MAX_WORKSPACE) + growth > MAX_WORKSPACE:
            raise _invalid("Private workspace storage quota exceeded.")
        if _tree_size(self.path.parent, MAX_PROJECT) + growth > MAX_PROJECT:
            raise _invalid("Project storage quota exceeded.")
        _write_text(existing, text)

    def request(self) -> tuple[str, dict[str, Any]]:
        path = self.path / "request.txt"
        if _safe_node(path).st_size > MAX_REQUEST:
            raise _invalid("Stored initialization request exceeds input quota.")
        text = path.read_text(encoding="utf-8")
        return text, _envelope(text)

    def prepare(self) -> dict[str, Any]:
        _, request = self.request()
        if not self.state["prepared"]:
            self.sdk_path.mkdir(mode=0o700, exist_ok=True)
            for kind in ("worldbook", "characters"):
                _write_text(self.sdk_path / f"{kind}.json", _json(request[kind]))
            history_root = self.sdk_path / "chat-history"
            history_root.mkdir(mode=0o700, exist_ok=True)
            store = ChatHistoryStore(history_root)
            for history_id, payload in request["chatHistory"].items():
                text = payload if isinstance(payload, str) else _json(payload)
                _write_text(history_root / f"{history_id}.json", text)
                try:
                    store.load(history_id)
                except ValueError:
                    raise _invalid("Invalid imported SDK chat history.") from None
            # Imported progress is retained, never trusted as the SDK's checkpoint.
            # Only process_novel may create sdk/progress.json for this source.
            self.state["snapshot"] = {
                "worldbook": request["worldbook"], "characters": request["characters"],
                "progress": request.get("progress"),
            }
            self.state["chatId"] = request.get("historyId")
            self.state["prepared"] = True
            self.save()
        return request

    def upload(self, text: str) -> None:
        if self.state["prepared"] or (self.path / "request.txt").exists():
            raise _invalid("Initialization is immutable; create a new session for different input.")
        try:
            chunk = _loads(text[len(UPLOAD_PREFIX):])
            index, total, data = chunk["index"], chunk["total"], chunk["data"]
            if type(index) is not int or type(total) is not int or not 1 <= total <= 1366:
                raise ValueError()
            if not isinstance(data, str) or not data or len(data) > 65536:
                raise ValueError()
            decoded = base64.b64decode(data, validate=True)
            if not decoded or len(decoded) > 49152:
                raise ValueError()
        except (ValueError, KeyError, TypeError, binascii.Error):
            raise _invalid("Invalid Lorewriter upload chunk.") from None
        if index != self.state.get("nextUpload", 0) or total != self.state.get("uploadTotal", total) or index >= total:
            raise _invalid("Upload chunks must arrive exactly once in order.")
        uploaded = self.state.get("uploadBytes", 0) + len(decoded)
        if uploaded > MAX_REQUEST:
            raise _invalid("Initialization exceeds 64 MiB.")
        root = self.path / "upload"
        root.mkdir(mode=0o700, exist_ok=True)
        self.check_quota()
        _write_text(root / f"{index}.txt", data)
        self.state.update(nextUpload=index + 1, uploadTotal=total, uploadBytes=uploaded)
        self.save()

    def commit_upload(self) -> str:
        total = self.state.get("uploadTotal", 0)
        if not total or self.state.get("nextUpload") != total:
            raise _invalid("Initialization upload is incomplete.")
        try:
            raw = b"".join(base64.b64decode((self.path / "upload" / f"{index}.txt").read_text(encoding="utf-8"), validate=True)
                           for index in range(total))
            if len(raw) != self.state["uploadBytes"] or len(raw) > MAX_REQUEST:
                raise ValueError()
            text = raw.decode("utf-8")
        except (ValueError, OSError):
            raise _invalid("Invalid or incomplete initialization upload.") from None
        _envelope(text)
        return text


class _StreamMonitor(NullMonitor):
    def __init__(self, on_text: Callable[[str], None], check: Callable[[], None]) -> None:
        self.on_output_delta = on_text
        self.check = check

    def on_chapter_start(self, chapter_index: int, title: str, resumed: bool = False) -> None:
        self.check()

    def on_chapter_done(self, chapter_index: int) -> None:
        self.check()


class AcpAgent:
    def __init__(self, emit: Callable[[dict[str, Any]], None], *, writer_factory: Callable[..., Any] = LoreWriter) -> None:
        self.emit = emit
        self.writer_factory = writer_factory
        self.initialized = False
        self.sessions: dict[str, Session] = {}
        self.active: dict[str, asyncio.Task[Any]] = {}

    def update(self, session_id: str, kind: str, text: str) -> None:
        # Messenger currently limits each stdout line to 192,000 bytes. Splitting
        # at 8K characters also handles JSON escaping and four-byte Unicode.
        for start in range(0, len(text), 8192):
            self.emit({
                "jsonrpc": "2.0", "method": "session/update",
                "params": {"sessionId": session_id, "update": {
                    "sessionUpdate": kind,
                    "content": {"type": "text", "text": text[start:start + 8192]},
                }},
            })

    @staticmethod
    def _root(params: dict[str, Any], *, create: bool) -> tuple[Path, Path]:
        cwd_value = params.get("cwd")
        if not isinstance(cwd_value, str) or not Path(cwd_value).is_absolute():
            raise _invalid("cwd must be an absolute existing project directory.")
        try:
            cwd = Path(cwd_value).resolve(strict=True)
        except (OSError, ValueError):
            raise _invalid("cwd must be an absolute existing project directory.") from None
        if not cwd.is_dir():
            raise _invalid("cwd must be an absolute existing project directory.")
        if params.get("mcpServers", []) != []:
            raise _invalid("This adapter does not support external MCP servers.")
        root = cwd / ".lorewriter-messenger"
        if create:
            root.mkdir(mode=0o700, exist_ok=True)
        _tree_size(root, MAX_PROJECT)
        return cwd, root

    def _session(self, params: dict[str, Any]) -> Session:
        session_id = _id(params.get("sessionId"))
        if session_id not in self.sessions:
            raise _invalid("Session is not open; call session/load first.")
        return self.sessions[session_id]

    async def dispatch(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        if method == "initialize":
            if type(params.get("protocolVersion")) is not int or params["protocolVersion"] != 1:
                raise _invalid("Only ACP protocol version 1 is supported.")
            self.initialized = True
            return {
                "protocolVersion": 1,
                "agentInfo": {"name": "lorewriter-acp", "version": "0.1.0"},
                "agentCapabilities": {
                    "loadSession": True,
                    "promptCapabilities": {"image": False, "audio": False, "embeddedContext": False},
                    "mcpCapabilities": {"http": False, "sse": False},
                },
                "authMethods": [],
            }
        if not self.initialized:
            raise RpcError(-32000, "Call initialize before using sessions.")
        if method in ("session/new", "session/load"):
            if len(self.sessions) >= 8:
                raise RpcError(-32000, "Worker session capacity exceeded; start another worker.")
            cwd, root = self._root(params, create=method == "session/new")
            if method == "session/new":
                if sum(1 for child in root.iterdir() if child.is_dir()) >= MAX_SESSIONS:
                    raise _invalid("Project session quota exceeded; archive old private sessions first.")
                session_id = uuid4().hex
                path = root / session_id
                path.mkdir(mode=0o700)
                session = Session(session_id, cwd, path, {
                    "version": 1, "status": "ready", "prepared": False,
                    "chatId": None, "snapshot": None, "turns": [],
                }, _lease(path / "worker.lock"))
                self.sessions[session_id] = session
                session.save()
                return {"sessionId": session_id, "configOptions": []}
            session_id = _id(params.get("sessionId"))
            if session_id in self.active:
                raise RpcError(-32000, "Session has an active prompt.")
            session = self.sessions.get(session_id)
            if session is not None and session.cwd != cwd:
                raise _invalid("Session belongs to another project directory.")
            if session is None:
                path = root / session_id
                _tree_size(path, MAX_WORKSPACE)
                lease = _lease(path / "worker.lock")
                try:
                    state = _read_json(path / "state.json")
                    if not isinstance(state, dict) or state.get("version") != 1:
                        raise _invalid("Invalid private ACP state.")
                    session = Session(session_id, cwd, path, state, lease)
                    self.sessions[session_id] = session
                except BaseException:
                    lease.close()
                    raise
            if session.state["status"] != "ready":
                raise RpcError(-32002, RECOVERY)
            if (session.path / "request.txt").exists():
                session.prepare()
            for turn in session.state["turns"]:
                user = "Lorewriter: " + session.request()[1]["title"] if turn["initial"] else turn["user"]
                self.update(session_id, "user_message_chunk", user)
                self.update(session_id, "agent_message_chunk", turn["assistant"])
            return {"configOptions": []}
        if method == "session/cancel":
            session = self._session(params)
            task = self.active.get(session.id)
            if task is not None:
                task.cancel()
            return {}
        if method == "session/prompt":
            return await self._prompt(self._session(params), params)
        raise RpcError(-32601, "Method not supported by lorewriter-acp.")

    async def _prompt(self, session: Session, params: dict[str, Any]) -> dict[str, Any]:
        if session.id in self.active:
            raise RpcError(-32000, "Session has an active prompt.")
        if session.state["status"] != "ready":
            raise RpcError(-32002, RECOVERY)
        blocks = params.get("prompt")
        if not isinstance(blocks, list) or not blocks or not all(
            isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)
            for block in blocks
        ):
            raise _invalid("Prompts must contain text content blocks only.")
        text = "\n".join(block["text"] for block in blocks)
        if not text.strip() or len(text.encode("utf-8")) > MAX_REQUEST:
            raise _invalid("Prompt is empty or exceeds the 64 MiB input quota.")
        session.check_quota()
        if text.startswith(UPLOAD_PREFIX):
            session.upload(text)
            return {"stopReason": "end_turn"}
        if text == COMMIT:
            if session.state["prepared"]:
                raise _invalid("Initialization has already been committed.")
            text = session.commit_upload()
        initial = not session.state["turns"]
        request_path = session.path / "request.txt"
        if not request_path.exists():
            _envelope(text)
            _write_text(request_path, text)
        elif initial:
            if session.request()[0] != text:
                raise _invalid("Initialization is immutable; create a new session for different input.")
        elif text.startswith(REQUEST_PREFIX):
            raise _invalid("Initialization is accepted only once; create a new session for another request.")
        request = session.prepare()
        output: list[str] = []
        output_bytes = 0
        buffered = ""

        def flush() -> None:
            nonlocal buffered
            if buffered:
                self.update(session.id, "agent_message_chunk", buffered)
                buffered = ""

        def stream(delta: str) -> None:
            nonlocal output_bytes, buffered
            output_bytes += len(delta.encode("utf-8"))
            if output_bytes > MAX_OUTPUT:
                raise RpcError(-32000, "Agent output quota exceeded; create a new session.")
            output.append(delta)
            buffered += delta
            if len(buffered) >= 256:
                flush()

        task = asyncio.current_task()
        assert task is not None
        self.active[session.id] = task
        # Durable intent precedes any SDK creation or paid call. Any uncertain
        # exit keeps this marker, so neither load nor prompt can repeat the call.
        session.state["status"] = "in_flight"
        session.save()
        try:
            monitor = _StreamMonitor(stream, session.check_quota)
            async with self.writer_factory(session.sdk_path, monitor=monitor) as writer:
                if initial and request["action"] == "extract":
                    character = next((entry["name"] for entry in request["characters"]
                                      if entry.get("id") == request.get("characterId")), None)
                    state = await writer.process_novel(
                        request["sourceText"],
                        instruction=request["instruction"] or "提取本章新增或确认的世界观和角色信息。",
                        max_retries=0,
                        rewrite=request["mode"] == "fanfic",
                        roleplay_character=character if request["mode"] == "cosplay" else None,
                    )
                    snapshot = state.to_dict()
                    progress_path = session.sdk_path / "progress.json"
                    snapshot["progress"] = _read_json(progress_path) if progress_path.exists() else None
                    session.state["snapshot"] = snapshot
                    stream("\n```lorewriter-output\n" + _json({
                        "version": 1, "novelId": request["novelId"], **snapshot,
                    }) + "\n```")
                else:
                    chat = writer.open_chat(session.state["chatId"])
                    session.state["chatId"] = _id(chat.id)
                    session.save()
                    message = request["message"] if initial else text
                    if request["instruction"].strip():
                        message = request["instruction"] + "\n\n" + message
                    response = await chat.reply(
                        message, mode="rewrite" if request["mode"] == "fanfic" else request["mode"],
                        load_mode=request["loadMode"], character_id=request.get("characterId"),
                        user_identity=request["nickname"], on_text=stream,
                    )
                    if not output and response:
                        stream(response)
                    # Preserve context as well as the actual SDK history ID.
                    session.state["snapshot"].update(writer.load_lore().to_dict())
            flush()
            session.check_quota()
            session.state["turns"].append({
                "initial": initial, "user": None if initial else text, "assistant": "".join(output),
            })
            session.state["status"] = "ready"
            session.save()
            return {"stopReason": "end_turn"}
        except asyncio.CancelledError:
            session.state["status"] = "blocked"
            session.save()
            return {"stopReason": "cancelled"}
        except Exception as exc:
            session.state["status"] = "blocked"
            session.save()
            raise RpcError(-32002, "LoreWriter operation failed. " + _failure_detail(exc) + " " + RECOVERY) from None
        finally:
            self.active.pop(session.id, None)

    async def handle(self, packet: Any) -> None:
        request_id = packet.get("id") if isinstance(packet, dict) else None
        notification = isinstance(packet, dict) and "id" not in packet
        try:
            if not isinstance(packet, dict) or packet.get("jsonrpc") != "2.0" or not isinstance(packet.get("method"), str):
                raise RpcError(-32600, "Invalid JSON-RPC request.")
            if not notification and type(request_id) not in (str, int):
                raise RpcError(-32600, "Invalid JSON-RPC request ID.")
            params = packet.get("params", {})
            if not isinstance(params, dict):
                raise _invalid("JSON-RPC parameters must be an object.")
            # A prompt without an ID cannot acknowledge completion or cancellation.
            if notification and packet["method"] != "session/cancel":
                return
            result = await self.dispatch(packet["method"], params)
            if not notification:
                self.emit({"jsonrpc": "2.0", "id": request_id, "result": result})
        except RpcError as exc:
            if not notification:
                self.emit({"jsonrpc": "2.0", "id": request_id, "error": {"code": exc.code, "message": exc.message}})
        except Exception:
            if not notification:
                self.emit({"jsonrpc": "2.0", "id": request_id, "error": {"code": -32603, "message": "Private session operation failed; no automatic retry was performed."}})

    async def close(self) -> None:
        tasks = list(self.active.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        for session in self.sessions.values():
            session.lease.close()
        self.sessions.clear()


async def serve(stdin: BinaryIO, stdout: BinaryIO, *, writer_factory: Callable[..., Any] = LoreWriter) -> None:
    """Use a bounded daemon reader, including on Windows (no pipe add_reader)."""
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=8)

    def reader() -> None:
        while True:
            try:
                line = stdin.readline(MAX_LINE + 1)
            except OSError:
                line = b""
            item = line if line else None
            try:
                asyncio.run_coroutine_threadsafe(queue.put(item), loop).result()
            except (RuntimeError, Exception):
                return
            if item is None or len(line) > MAX_LINE:
                return

    def emit(packet: dict[str, Any]) -> None:
        stdout.write((_json(packet) + "\n").encode("utf-8"))
        stdout.flush()

    agent = AcpAgent(emit, writer_factory=writer_factory)
    pending: set[asyncio.Task[Any]] = set()
    request_ids: set[tuple[type, Any]] = set()
    thread = threading.Thread(target=reader, name="lorewriter-acp-stdin", daemon=True)
    thread.start()
    try:
        while (line := await queue.get()) is not None:
            if len(line) > MAX_LINE:
                emit({"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Input line exceeds 192,000 bytes; closing transport."}})
                break
            try:
                packet = _loads(line.decode("utf-8"))
            except (ValueError, UnicodeError, RecursionError):
                emit({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Invalid JSON."}})
                continue
            if isinstance(packet, dict) and packet.get("method") == "session/prompt":
                request_id = packet.get("id")
                key = (type(request_id), request_id) if type(request_id) in (str, int) else None
                if key is not None and (key in request_ids or len(pending) >= 8):
                    emit({"jsonrpc": "2.0", "id": request_id, "error": {"code": -32600, "message": "Duplicate or excessive active request."}})
                    continue
                if key is not None:
                    request_ids.add(key)
                task = asyncio.create_task(agent.handle(packet))
                pending.add(task)

                def completed(done: asyncio.Task[Any], key: Any = key) -> None:
                    pending.discard(done)
                    if key is not None:
                        request_ids.discard(key)

                task.add_done_callback(completed)
                await asyncio.sleep(0)
            else:
                await agent.handle(packet)
    finally:
        await agent.close()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)


def main() -> None:
    # HTTP libraries can log request headers or exception bodies. The bridge
    # emits only fixed diagnostics and ACP packets; credentials stay in env.
    logging.disable(logging.CRITICAL)
    if os.name != "nt":
        os.umask(0o077)
    try:
        asyncio.run(serve(sys.stdin.buffer, sys.stdout.buffer))
    except (KeyboardInterrupt, BrokenPipeError, OSError):
        return


if __name__ == "__main__":
    main()
