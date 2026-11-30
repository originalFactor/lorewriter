from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from .chat import LoreChatApp, load_lore_state
from .chat_history import ChatHistoryStore
from .llm import OpenAIChatClient


def _bounded_integer(value: str, option: str, maximum: int) -> int:
    try:
        number = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"{option} must be an integer") from exc
    if not 0 <= number <= maximum:
        raise argparse.ArgumentTypeError(f"{option} must be between 0 and {maximum}")
    return number


def _summary_token_threshold(value: str) -> int:
    return _bounded_integer(value, "--summary-token-threshold", 10_000_000)


def _summary_keep_turns(value: str) -> int:
    return _bounded_integer(value, "--summary-keep-turns", 1000)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="lorewriter-chat",
        description="Chat with a novel using its worldbook and character cards.",
    )
    parser.add_argument("--web", action="store_true", help="launch the local browser UI instead of the TUI")
    parser.add_argument("--port", type=int, default=8765, help="local Web UI port (default: 8765)")
    parser.add_argument(
        "--lore-dir",
        type=Path,
        default=Path("lore-output"),
        help="directory containing worldbook.json and characters.json",
    )
    history_options = parser.add_mutually_exclusive_group()
    history_options.add_argument(
        "--list-chats", action="store_true", help="list saved chats without an API key"
    )
    history_options.add_argument(
        "--resume", nargs="?", const="", metavar="SESSION_ID",
        help="resume a saved chat; omit SESSION_ID to resume the most recently updated chat",
    )
    parser.add_argument(
        "--load-mode",
        choices=("full", "lazy"),
        default=None,
        help="lore context loading: full or lazy (default: saved mode on resume, otherwise full)",
    )
    parser.add_argument(
        "--summary-token-threshold",
        type=_summary_token_threshold,
        default=None,
        metavar="TOKENS",
        help="summarize context before the next reply when API total_tokens reaches this value; 0 disables (default: saved value on resume, otherwise 32000)",
    )
    parser.add_argument(
        "--summary-keep-turns",
        type=_summary_keep_turns,
        default=None,
        metavar="N",
        help="keep the most recent N complete user turns in context (default: saved value on resume, otherwise 8)",
    )
    parser.add_argument(
        "--model",
        default=os.getenv("LOREWRITER_MODEL", "gpt-4o-mini"),
        help="chat model (default: LOREWRITER_MODEL or gpt-4o-mini)",
    )
    parser.add_argument(
        "--base-url",
        default=os.getenv("OPENAI_BASE_URL"),
        help="optional OpenAI-compatible API base URL",
    )
    parser.add_argument(
        "--api-key",
        default=os.getenv("OPENAI_API_KEY"),
        help="API key (default: OPENAI_API_KEY)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    history_store = ChatHistoryStore(args.lore_dir / "chat-history")
    if args.list_chats:
        try:
            records = history_store.list_sessions()
        except (OSError, ValueError) as exc:
            print(f"cannot list chats: {exc}", file=sys.stderr)
            return 2
        if not records:
            print(f"No saved chats in {history_store.root}")
        else:
            print("ID\tUPDATED\tMODE\tTITLE")
            for record in records:
                print(f"{record.id}\t{record.updated_at}\t{record.mode}\t{record.title}")
        return 0
    if args.web:
        from .web import serve

        return serve(
            {**vars(args), "load_mode": args.load_mode or "full", "initial_view": "chat"},
            port=args.port,
        )
    if not args.api_key:
        print("missing API key: pass --api-key or set OPENAI_API_KEY", file=sys.stderr)
        return 2
    try:
        state = load_lore_state(args.lore_dir)
    except ValueError as exc:
        print(f"cannot load lore: {exc}", file=sys.stderr)
        return 2

    try:
        record = history_store.load(args.resume or None) if args.resume is not None else None
        load_mode = args.load_mode or (record.load_mode if record is not None else "full")
        if record is not None:
            record.load_mode = load_mode
        app = LoreChatApp(
            state, OpenAIChatClient(args.api_key, args.model, args.base_url),
            load_mode=load_mode, history_store=history_store, record=record,
            summary_token_threshold=args.summary_token_threshold,
            summary_keep_turns=args.summary_keep_turns,
        )
    except (OSError, ValueError) as exc:
        print(f"cannot resume chat: {exc}", file=sys.stderr)
        return 2
    try:
        app.run()
    except KeyboardInterrupt:
        return 130
    return 0
